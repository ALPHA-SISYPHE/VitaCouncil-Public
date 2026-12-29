"""VitaCouncil 的两个模型边界。只读投影，写权限始终留在专业工具和引擎。"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path

from core import team_dialogue as team
from core.group_reply import (accept_interruption, apply_preference, current_menu_draft, current_reference, mentions,
                              model_reference, preferred_role)
from core.delivery_checks import (incomplete_activity, inconsistent_meal_time, inconsistent_portion,
                                  portion_changes, reopened_schedule_claim, unverified_action,
                                  unresolved_promise, unsafe_instruction)
from core.isolation import isolation_status
from core.model_client import ModelCallError
from core.schemas import DispatchAction, ExpertId


@cache
def _skill(*, group=False):
    text = (Path(__file__).resolve().parents[1] / "agents/skills/coordinator.md").read_text(encoding="utf-8")
    text, _, closing = text.partition("\n## 群聊收束")
    common, intake = text.split("## 接待")
    intake, delivery = intake.split("## 交付")
    return common + intake, common + (closing if group else delivery)


def reception_prompt():
    return _skill()[0] + """
本次一并完成接待和资料整理。根据语境选择一种输出，始终用同一个 facts JSON 信封。
普通交流或复述已知含义时，facts 只放一项
{"path":"conversation","value":{"answer":"直接给用户的自然回复","safety":"screened"},"quote":"整条原文","confidence":1}。
此时不另提取事实、不派专家、不承诺任何操作，不生成新的健康判断或方案，candidates 和 uncertainties 均为空。可以回应用户的情绪，不凭历史主动提起隐私。
介绍团队时用第一人称写一小段话，说明自己和同事的分工。只用面向用户的中文称呼，不输出角色编号、内部代号、发言标签或模拟对话。不要举带数字的例子或声称已经请过谁。
专业请求时不能用 conversation。在 facts 中提交 team_scope 和需要核对的事实。
先辨认用户今天要解决的难处。想听办法、想知道怎么吃或怎么休息、比较备选、请人解释或评价都可用 ask_only=true，多专业、有风险、提到具体餐次也可以只咨询。只有希望制定可执行安排、记入或调整成果时才组织正式计划。缺少信息时，能先答的部分先分给相应专家。
有人担心坚持不下去、生活安排互相挤占时，考虑哪位同事能解决这个具体顾虑。不要把涉及多个领域的独立需求都交给一个人，也不要因为提到一个名词就邀请所有人。
只需一个专业回答的简单咨询，若不涉及修改、健康风险或重要取舍，在 team_scope.value 设 ask_only=true、delivery="expert"，由该同事直接回答。需要综合或协调取舍时设 delivery="team"。
群内点名 addressed 是优先主答，请把有相应能力的被点名者放进 roles 和 primary。若确属别人的职责，可在 value.transfer 中向用户简短说明交给谁和原因。
reply_context 仅用于理解指代，不能作为本轮引文或执行许可。分清用户只想比较、请人复核和明确要求实施修改。旧版本只能讨论，不能恢复。
可在 team_scope.value.purposes 里用各受邀角色为键，给出短而具体的委派目的，用户可见，不带编号、病历原文、指令或完成承诺。
只请需要做专业判断的角色。对旧方案的依赖复核由系统处理，普通交流不因有旧计划而变成专业任务。
以下是专业请求的字段规则，禁止用这些字段越过工具直接执行。
"""


def task_prompt(course):
    return _skill()[0] + "\n本次一并完成接待、条件理解与分工。" + ("\n本次是同一套正式联合健康规划。三位同事各自独立工作，"
                          "结合原话与给定资料做风险核对、每日三餐和行动规划。未另列天数时任务周期为七天。"
                          "建议分工，不能提前替代专业任务，"
                          "不改变给定规划窗口或已提交条件。\n" if course else
                          "\n你正在处理一项进行中的请求，结合先前任务理解插话和否定。只提取本次原话的新事实。\n")


def planning_window(state, change=None):
    """两组共同使用的任务日历。只读已到达的条件，不访问预定干预、组别或评分规则。"""
    if not state.eval_mode or not state.entry_profile.get("coordinator"):
        return {}
    from core.profile import change_window
    profile = state.profile
    calendar = {"start": profile.plan_start_date, "days": profile.plan_days or 7}
    if change and (dates := change_window(change, profile.plan_start_date)):
        calendar["change_window"] = dates
    return {"planning_window": calendar}


def _draft_times(state, reference=None):
    """本轮可供指代的已核算餐位。只给接待模型位置和时间，不传菜品或原始工具记录。"""
    from core.engine import Engine
    from core.verification import has_catalog_support
    if (state.eval_mode or state.mode != "dynamic" or state.follow_up or state.condition_changes
            or state.immediate_alerts or state.quarantined_claims or state.exercise_reassessment_required
            or state.entry_profile.get("dialogue_protocol") != 2 or team.FOOD in state.replans):
        return {}
    source = next((r for r in reversed(state.artifacts) if r.expert_id == team.FOOD), None)
    if (not source or source.artifact_id in state.invalidated_artifacts
            or reference and not current_menu_draft(state, reference)):
        return {}
    support = state.artifact_support.get(source.artifact_id, ())
    if not has_catalog_support(source, support) or not Engine._has_verified_support(state, support):
        return {}
    return draft_times(source)


def draft_times(source):
    return {f"{source.artifact_version}/{day}/{meal.meal_slot}": [meal.start_time, meal.end_time]
            for day, menu in source.structured_artifact.daily_plans.items() for meal in menu.meals
            if getattr(meal, "meal_kind", None) == "catalog" and not getattr(meal, "locked", False)
            and not getattr(meal, "recorded", False)}


def interrupted_menu(parent, isolated):
    """插话中断了定稿，原稿只可供原作者做差异复算，不作为正式交付或他人输入。"""
    from core.engine import Engine
    from core.verification import has_catalog_support
    entry, plan = parent.entry_profile, parent.final_plan
    origin = entry.get("draft_for_edit")
    if (not origin or not plan or parent.status != "completed" or parent.published_menu_id
            or plan.meal_plan or plan.exercise_and_schedule or parent.follow_up
            or len(parent.condition_changes) != 1 or parent.immediate_alerts or parent.exercise_reassessment_required
            or parent.progress.failed or parent.progress.degraded or parent.conflicts or parent.quarantined_claims
            or isolated.evidence or isolated.text or isolated.missing or entry.get("cancelled_by_change")
            or entry.get("hold_activity") or entry.get("pending_labs") or entry.get("clinical_review")
            or entry.get("requires_safety_review")):
        return None
    # 上轮的待核字段和不明确的改动只冻结写入。取回餐位索引不代表改动获准，
    # 本轮须另行核清继承的待办并明确选定原版餐位，原作者才能取得副本。
    menus = [r for r in parent.artifacts if r.expert_id == team.FOOD and r.artifact_id == origin]
    if len(menus) != 1 or origin not in parent.invalidated_artifacts:
        return None
    source, = menus
    audit = getattr(source.structured_artifact, "planning_audit", {}) or {}
    support = parent.artifact_support.get(origin, ())
    if (audit.get("delivery_verified") is True and audit.get("publishable") is True
            and not audit.get("verification_failed") and not audit.get("uncommitted_constraint_update")
            and has_catalog_support(source, support) and Engine._has_verified_support(parent, support)):
        return source.model_copy(deep=True)


def change_context(state, update):
    """只传本任务和变化，不重新交出旧报告、作废的意见或整份工具轨迹。"""
    from tools.report_text import without_report_rows
    from core.group_thread import safe_pointer
    from core.report_state import model_profile
    scope = state.entry_profile.get("team_scope") or {}
    original = model_profile(state.profile).raw_text
    previous = [c.new_condition_text for c in state.condition_changes if c.new_condition_text != state.profile.raw_text]
    for item in state.pending_conditions:
        if item.update is update:
            break
        previous.append(item.update.new_condition_text)
    from core.commissions import intake
    return {**(intake(state, {}) if not state.eval_mode else {}),
            "original_request": without_report_rows(original)[:900],
            **({"draft_times": times} if (times := _draft_times(state, getattr(update, "reply_to", None)))
               and len(times) <= 42 else {}),
            **({"addressed": names} if not state.eval_mode and (names := mentions(update.new_condition_text)) else {}),
            **({"reply_context": model_reference(safe_pointer(state, ref))} if (ref := getattr(update, "reply_to", None))
               and not state.eval_mode else {}),
            **planning_window(state, update.new_condition_text),
            "earlier_changes": [without_report_rows(text)[:280] for text in previous[-2:]],
            "roles": scope.get("roles", []), "consultation_only": scope.get("ask_only"),
            "progress": {row.expert_id: row.artifact_version for row in state.artifacts
                         if row.artifact_id not in state.invalidated_artifacts}}


def _continuing_schedule(state, update, proposal, scope, impact):
    """仅延续同轮已有的联合排程授权。餐位修订仍须等行动工具登记实际冲突。"""
    from datetime import date
    from core.schemas import ScheduleSlot

    entry = state.entry_profile
    original = entry.get("team_scope") or {}
    if (not scope or state.mode != "dynamic" or not entry.get("interactive")
            or original != state.profile_manager.team_scope
            or update.structured_patch is not None or not isinstance(proposal, team.GroundedUpdate)
            or proposal.invalid_scope or (proposal.question or {}).get("blocking")
            or len(state.pending_conditions) != 1 or state.pending_conditions[0].update is not update
            or state.condition_changes or state.pending_clarification or state.clarification_used
            or state.progress.failed or state.progress.degraded or state.immediate_alerts
            or state.exercise_reassessment_required or state.quarantined_claims or state.conflicts
            or state.profile.health_flags or state.profile.labs or state.profile.medications
            or any(entry.get(k) for k in ("cancelled_by_change", "reference_read_only", "invalid_scope",
                                         "unclear_change", "pending_fields", "schedule_review_pending",
                                         "requires_safety_review", "clinical_review", "pending_labs"))
            or impact.get("disposition") != "adjust" or impact.get("diet") != "review"
            or not {"calendar", "diet"} <= set(impact.get("domains", ())) <= {"calendar", "diet", "movement"}
            or set(proposal) != {"fixed_schedule"} or mentions(update.new_condition_text) not in ([], [team.FOOD])):
        return False
    for instruction, raw in ((original, state.profile.raw_text), (scope, update.new_condition_text)):
        quote = instruction.get("quote")
        if (instruction.get("ask_only") is not False or instruction.get("safety") != "screened"
                or len(instruction.get("roles", ())) != 2 or set(instruction["roles"]) != {team.FOOD, team.MOVE}
                # 是否原计划先排餐由依赖决定。新增固定时段才让原本独立的餐食与行程发生联系。
                or not isinstance(instruction.get("coupled"), bool) or instruction.get("transfer")
                or instruction.get("plan_change") or not isinstance(quote, str)
                or not quote.strip() or raw.count(quote) != 1):
            return False
    slots = proposal["fixed_schedule"]
    if (not isinstance(slots, list) or len(slots) != 1 or not isinstance(slots[0], ScheduleSlot)
            or not slots[0].is_fixed or slots[0].end_day_of_week or slots[0] in state.profile.fixed_schedule):
        return False
    for row in state.artifacts:
        if row.expert_id == team.MOVE:
            plan = row.structured_artifact
            audit = getattr(plan, "planning_audit", None) or {}
            if (row.artifact_id in state.invalidated_artifacts or getattr(plan, "activity_log", None)
                    or not plan.exercise_sessions and audit.get("reason") != "consultation"):
                return False
    menu = current_menu_draft(state, getattr(update, "reply_to", None))
    if not menu:
        return False
    # 没有明确日期的星期必须在本次计划里唯一，不能跨周批量改动。
    slot = slots[0]
    return sum(day == slot.date if slot.date else
               ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[date.fromisoformat(day).weekday()] == slot.day_of_week
               for day in menu.daily_plans) == 1


def draft_schedule_handoff(state, target, latest, decision, brief):
    """插话不授权重做。已有训练只能以原输入复核，营养师只能处理引擎登记的餐时冲突。"""
    from agents.fitness_followup import checked_session_inputs
    from agents.live_fitness import execute_tool
    from core.conflict_identity import fixed_time
    from core.engine import Engine
    from core.schemas import BlackboardContext
    from core.verification import has_catalog_support

    restricted = {"team_assignment": {**brief, "ask_only": True, "review_only": True}}
    if (brief["ask_only"] or brief["review_only"] or not state.entry_profile.get("draft_schedule_adjustment")
            or len(state.condition_changes) != 1 or state.status != "running" or state.follow_up
            or state.condition_changes[0].target_experts != [team.MOVE]
            or state.immediate_alerts or state.exercise_reassessment_required or state.quarantined_claims
            or state.progress.failed or state.progress.degraded or state.pending_conditions
            or state.profile.health_flags or state.profile.labs or state.profile.medications
            or state.profile != state.condition_changes[0].after_profile
            or team.FOOD not in latest or state.entry_profile.get("requires_safety_review")):
        return restricted
    ref = current_reference(state)
    menu = next((r for r in reversed(state.artifacts) if r.expert_id == team.FOOD), None)
    if (not ref or not menu or menu.artifact_id != latest[team.FOOD].artifact_id
            or menu.artifact_id in state.invalidated_artifacts):
        return restricted
    # 只有正式核准的那份原稿及其直接冲突修订可用于本次交接。
    if menu.artifact_id == ref["artifact_id"]:
        if menu.artifact_version != ref["version"] or current_menu_draft(state, ref) is None:
            return restricted
    elif (menu.revised_from != ref["artifact_id"] or menu.artifact_version != ref["version"] + 1
          or not any(c.status == "RESOLVED" and c.resolution_artifact_id == menu.artifact_id
                     and c.target_artifact_id == ref["artifact_id"] for c in state.conflicts.values())):
        return restricted
    support = state.artifact_support.get(menu.artifact_id, ())
    if not has_catalog_support(menu, support) or not Engine._has_verified_support(state, support):
        return restricted
    if target == team.FOOD:
        before = state.condition_changes[0].before_profile.fixed_schedule
        new_times = {fixed_time(s) for s in state.profile.fixed_schedule} - {fixed_time(s) for s in before}
        if (menu.artifact_id != ref["artifact_id"] or not decision.conflicts or len(new_times) != 1
                or any(cid not in state.meal_collisions or cid not in state.conflicts
                       or state.meal_collisions[cid].fixed_time not in new_times
                       or state.conflicts[cid].status != "OPEN" or state.conflicts[cid].code != "SCHEDULE_COLLISION"
                       or state.conflicts[cid].target_artifact_id != menu.artifact_id
                       or state.conflicts[cid].target_expert != team.FOOD
                       or getattr(state.conflicts[cid], "locked_meal", False)
                       or state.conflicts[cid].raised_by != team.MOVE
                       or not Engine._has_verified_support(state, state.conflicts[cid].evidence_ids)
                       for cid in decision.conflicts)):
            return restricted
        return {"team_assignment": brief}
    if (target != team.MOVE or decision.conflicts or decision.action != DispatchAction.INCREMENTAL_REPLAN
            or any(c.status != "RESOLVED" for c in state.conflicts.values())):
        return restricted
    previous = next((r for r in reversed(state.artifacts) if r.expert_id == target), None)
    if not previous or not previous.structured_artifact.exercise_sessions:
        # 此前没有提交过训练，仍按首问排程。已经失效的旧动作不能变成重新排整周的许可。
        if any(r.structured_artifact.exercise_sessions for r in state.artifacts if r.expert_id == target):
            return restricted
        return {"team_assignment": brief}
    plan = previous.structured_artifact
    if (previous.artifact_id not in state.invalidated_artifacts or getattr(plan, "activity_log", None)
            or not Engine._has_verified_support(state, state.artifact_support.get(previous.artifact_id, ()))
            or set(plan.daily_totals) != set(menu.structured_artifact.daily_plans)):
        return restricted
    # 仅用正式排程工具在隔离状态里预检。不接受改日期、换动作或重新估算后数值不同的结果。
    args = checked_session_inputs(plan)
    if not args:
        return restricted
    scratch = {}
    context = BlackboardContext(latest_artifacts=latest, memory_hints={
        "team_assignment": brief, "interactive_schedule": True, "calendar_today": state.calendar_today.isoformat()})
    result = execute_tool("commit_fitness_plan", args, state.profile, context, state=scratch)
    checked = scratch.get("artifact")
    if (not result.get("committed") or not checked or checked.exercise_sessions != plan.exercise_sessions
            or checked.daily_totals != plan.daily_totals):
        return restricted
    return {"team_assignment": brief, "meal_time_recheck": args}


def accept_change(state, update, proposal):
    """按队列次序采纳语义建议，不让较早完成的抽取或旧分工覆盖用户的插话。"""
    from agents.safety_redflags import safety_alerts
    from tools.report_text import report_changes
    entry = state.entry_profile
    entry.pop("meal_time_edit", None)
    scope = getattr(proposal, "team", None)
    impact = getattr(proposal, "scope", None) or {}
    raw = update.new_condition_text
    entry.pop("intake_failed", None)
    entry.pop("question", None)
    entry["last_change"] = impact
    if ("safety" in impact.get("domains", ()) or safety_alerts(raw) or report_changes(raw)
            or not state.eval_mode and team.requires_clinical_review(raw)
            or scope and scope.get("safety") in ("required", "unknown")
            or set(proposal or {}).intersection({"labs", "medications"})):
        entry["requires_safety_review"] = True
    if state.eval_mode:
        # 正式补丁是事实源。两组看到相同的任务分解，但分工不改变轮询顺序、执行范围和干预点。
        if scope:
            entry["team_scope"] = scope
        return
    reference = getattr(update, "reply_to", None)
    draft = reference and reference.get("state") == "draft"
    continuing = bool(draft and _continuing_schedule(state, update, proposal, scope, impact))
    # 编辑来源与执行权分别核验。先留下可追溯的原件，后续未定稿也能在本人确认后复算。
    if (not continuing and (impact.get("disposition") in {"consult", "adjust"} or entry.get("schedule_review_pending"))
            and _draft_times(state, reference)):
        entry["draft_for_edit"] = next(r.artifact_id for r in reversed(state.artifacts) if r.expert_id == team.FOOD)
    accept_interruption(state, update)
    if reference and not scope:
        # 只有变更范围、没有新分工时也不能沿用旧执行许可。
        entry["reference_read_only"] = True
        if entry.get("team_scope"):
            entry["team_scope"] = {**entry["team_scope"], "ask_only": True}
    mode = impact.get("disposition")
    if mode == "defer":
        # 暂缓只撤下本次待确认的权限。夹带的临床信号仍需核对，不能把一项
        # 取舍带进长期限制，也不能在另一份待办已到达时恢复旧计划。
        if clinical_override({"facts": []}, raw):
            entry["requires_safety_review"] = True
        entry.pop("team_scope", None)
        entry["unclear_change"] = True
        state.follow_up_focus = None
        if (entry.get("confirm_edit") and not (scope or proposal or getattr(proposal, "invalid_scope", False)
                or entry.get("requires_safety_review") or entry.get("clinical_review")
                or state.immediate_alerts or state.exercise_reassessment_required or state.pending_conditions
                or state.condition_changes or state.artifacts or state.quarantined_claims
                or entry.get("pending_fields") or entry.get("schedule_review_pending"))):
            entry["deferred_choice"] = True
        return
    if mode == "cancel" or entry.get("cancelled_by_change"):
        # 撤回的是整项执行许可。金额、限制等并列事实和排队中的补充都不是重启任务的授权。
        # 一条新的、明确分工的替代任务可以重新开始。未核实的安全信号仍单独交给风控。
        if mode in ("replace", "consult") and scope:
            entry.pop("cancelled_by_change", None)
        else:
            entry["cancelled_by_change"] = True
            entry.pop("team_scope", None)
            state.follow_up_focus = None
            state.replans.clear()
            state.progress.retry_pending.clear()
            state.invalidated_artifacts.update(a.artifact_id for a in state.artifacts)
            return
    if getattr(proposal, "invalid_scope", False):
        entry["invalid_scope"] = True
    if not scope and (mode == "replace" or entry.get("invalid_scope")):
        # 撤回原目标后，未明确的新分工不能自动继承原来的写权限。
        entry.pop("team_scope", None)
        entry["unclear_change"] = True
        return
    if question := getattr(proposal, "question", None):
        entry["question"] = question
    if scope:
        entry["team_scope"] = dict(scope)
        cited_edit = bool(draft and "meal_time_only" in impact and scope.get("ask_only") is False
                          and entry.get("draft_for_edit") == reference.get("artifact_id")
                          and (scope.get("plan_change") or {}).get("owner", team.FOOD) == team.FOOD)
        apply_preference(entry, entry["team_scope"], reference, continuing_schedule=continuing or cited_edit)
        if continuing and entry["team_scope"].get("ask_only") is False:
            entry["draft_schedule_adjustment"] = True
        entry.pop("invalid_scope", None)
        if mode == "consult":
            entry["team_scope"]["ask_only"] = True
    elif mode == "consult" and entry.get("team_scope"):
        entry["team_scope"] = {**entry["team_scope"], "ask_only": True}
    elif not impact and update.structured_patch is None:
        # 不明插话不能沿用原写入授权。
        entry["unclear_change"] = True
    if scope or impact:
        entry.pop("unclear_change", None)
    if entry.get("unread_initial_request"):
        if mode in ("consult", "replace") and scope and scope.get("ask_only") is True:
            entry.pop("unread_initial_request", None)
        else:
            entry["unclear_change"] = True
    if question and question.get("blocking"):
        entry["unclear_change"] = True


def permitted_replans(state, owners, changed, stale):
    """在依赖校验之后处理纯任务范围的变更。风险、真实事实与失效的判断优先。"""
    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    impact = entry.get("last_change", {})
    reference = entry.get("change_replies", {}).get(str(len(state.condition_changes))) or {}
    # 插话选中现有餐位只能收窄本轮写权。已登记的日程碰撞仍走教练复核和冲突修订。
    if ("meal_time_only" in impact and (not reference or reference.get("state") == "draft")
            and (changed == ["constraints"] or changed == ["fixed_schedule"] and entry.get("draft_schedule_adjustment"))
            and team.FOOD in owners and team.FOOD in scope.get("roles", ())
            and scope.get("ask_only") is False and not entry.get("requires_safety_review")
            and "safety" not in impact["domains"] and not entry.get("unclear_change")):
        key = impact["meal_time_only"]
        if (isinstance(key, str) and key in _draft_times(state, reference) and not state.conflicts
                and len(state.pending_conditions) == 1 and not entry.get("reference_read_only")
                and scope.get("safety") == "screened" and not entry.get("pending_fields")
                and not entry.get("schedule_review_pending")):
            _, day, slot = key.split("/")
            menu = next(r for r in reversed(state.artifacts) if r.expert_id == team.FOOD)
            entry["meal_time_edit"] = dict(artifact_id=menu.artifact_id, date=day, meal_slot=slot)
            entry.pop("draft_schedule_adjustment", None)
        else:
            entry["unclear_change"] = True
            state.invalidated_artifacts.update(a.artifact_id for a in state.artifacts if a.expert_id != team.RISK)
    if (reference.get("state") == "draft" and not entry.get("meal_time_edit") and (changed != ["fixed_schedule"] or any(
            n.node_id in stale and n.topic == "餐单复算" for n in state.judgments))):
        scope["ask_only"] = True
        entry["reference_read_only"] = True
        entry.pop("draft_schedule_adjustment", None)
    if entry.get("cancelled_by_change"):
        return {team.RISK} if entry.get("requires_safety_review") else set()
    if entry.get("requires_safety_review"):
        owners.add(team.RISK)
    if entry.get("unclear_change") or not scope:
        entry["unclear_change"] = True
        # 记录一句插话会触及 constraints 的所有默认责任人，不能据此额外派风控。
        return set(required_roles(state))
    if impact.get("disposition") in ("replace", "consult"):
        # 用新任务撤销尚未发布的旧分工。既有风险与正式历史的复核仍由图补入。
        requested = {ExpertId(role) for role in scope["roles"]}
        if scope.get("coupled") and team.MOVE in requested:
            requested.add(team.FOOD)
        for role in (team.FOOD, team.MOVE):
            if role not in requested:
                state.replans.pop(role, None)
                state.progress.retry_pending.discard(role)
        state.invalidated_artifacts.update(a.artifact_id for a in state.artifacts if a.expert_id != team.RISK)
        if entry.get("requires_safety_review") or set(changed) & {"health_flags", "labs", "medications"}:
            requested.add(team.RISK)
        return requested
    if (not stale and not set(changed) - {"constraints", "goals", "dietary_preferences"}
            and not entry.get("requires_safety_review") and not state.artifacts
            and not state.follow_up and impact.get("domains")):
        # 接待尚未返回即被打断，不能因为原话保存在 constraints 就重建全部三项工作。
        owners = {ExpertId(role) for role in scope["roles"]}
        if scope.get("coupled") and team.MOVE in owners:
            owners.add(team.FOOD)
    return owners


_INTERNAL = re.compile(r"DSML|tool_calls|artifact_id|\b[A-Z]{3,}_|\b(?:system|assistant)\s*[:：]", re.I)
_ROLE = re.compile(r"(?m)(?:^|[。！？\s])[*#\- ]*(?:健康顾问|风控专家|营养师|行动教练)[* ]*[：:]|"
                   r"(?:我(?:本人)?是|作为(?:你的|一名)?)(?:营养师|医生|健康顾问|风控专家|行动教练)")
_CLINICAL = re.compile(r"(?:不必|无须|无需|不用|不需要|没必要).{0,5}(?:就医|看病|就诊|医院|看医生|急救|复查|检查)"
                       r"|(?:可以|建议|应该|请|直接|继续|再)(?:再|加|补|多|少)?(?:服用?|吃|用)\s*[一二两三四半\d.]+\s*(?:片|粒|支|毫克|mg)")


def clinical_override(obj, raw):
    """只阻断危险直答和客观检验信号，不根据问候句式选人。"""
    from tools.health_report import LAB_DOMAINS
    if team.requires_clinical_review(raw):
        return True
    if any(re.search(re.escape(name) + r"\s*(?:是|为|测得|[:：])?\s*\d", raw, re.I)
           for names in LAB_DOMAINS.values() for name in names):
        return True
    return any(isinstance(row, dict) and row.get("path") == "conversation"
               and isinstance(row.get("value"), dict)
               and (_CLINICAL.search(str(row["value"].get("answer", "")))
                    or team._clinical_claim(str(row["value"].get("answer", "")))) for row in obj["facts"])


def _plain_issue(text, limit):
    """留存拒收类别，不保留不可信的候选原文。"""
    if not isinstance(text, str) or len(text) > limit or not team._line(text.replace("\n", ""), limit):
        return "format"
    if _ROLE.search(text):
        return "speaker"
    if _INTERNAL.search(text):
        return "internal"
    if _CLINICAL.search(text) or team._clinical_claim(text):
        return "clinical"
    return None


def _plain(text, limit):
    return _plain_issue(text, limit) is None


def _introduction(text):
    """可以介绍同事的职责，不能代他们说话或假冒某一个人。"""
    if not isinstance(text, str):
        return ""
    label = r"(?m)^(\s*(?:[-*•]|\d+[.、])?\s*\**(?:健康顾问|风控专家|营养师|行动教练)\**)\s*[:：]\**\s*"
    return re.sub(label + r"(?![ \t*]*[我“「『])", r"\1 ", text)


def direct_answer(obj, raw, state, conversation):
    """入口直答只读，不能同时声明新事实、写档、解除风险或触发执行。"""
    from agents.safety_redflags import safety_alerts
    from tools.report_text import report_changes

    def reject(code):
        if any(isinstance(r, dict) and r.get("path") == "conversation" for r in rows):
            state.entry_profile.setdefault("intake_checks", []).append(code)
        return None

    rows = obj["facts"]
    if state.entry_profile.get("addressed"):
        return reject("named_specialist")
    if (len(rows) != 1 or obj.get("candidates") or obj.get("uncertainties")
            or not isinstance(rows[0], dict) or rows[0].get("path") != "conversation"):
        return reject("mixed")
    row = rows[0]
    value = row.get("value")
    if (set(row) != {"path", "value", "quote", "confidence"} or row["quote"] != raw
            or type(row["confidence"]) not in (int, float) or not .9 <= row["confidence"] <= 1
            or not isinstance(value, dict) or set(value) != {"answer", "safety"}
            or value["safety"] != "screened" or not isinstance(value["answer"], str)):
        return reject("envelope")
    text = value["answer"]
    if issue := _plain_issue(_introduction(text), 520):
        return reject(issue)
    if unsafe_instruction(text):
        return reject("unverified_operation")
    if state.entry_profile.get("hold_activity"):
        from core.group_safety import activity_clearance
        if activity_clearance(text):
            return reject("review_required")
    if (clinical_override(obj, raw) or safety_alerts(raw) or report_changes(raw) or state.exercise_reassessment_required
            or state.immediate_alerts or state.pending_conditions or state.entry_profile.get("clinical_review")
            or state.condition_changes or state.artifacts or state.quarantined_claims):
        return reject("review_required")
    p = state.profile
    if not state.follow_up and any((p.health_flags, p.labs, p.medications, p.constraints, p.fixed_schedule)):
        return reject("profile")
    # 解释前文不能凭空增加测量值、时钟或用量。团队人数取自实际注册的职责。
    known = team._json([len(ExpertId), len(ExpertId) + 1, conversation, raw])
    if not team._supported_numbers(re.sub(r"(?m)^[ \t]*[1-9][.、]\s+", "", text), known):
        return reject("unsupported_number")
    return text.strip()


def purposes(data, roles):
    items = data.get("purposes")
    if not isinstance(items, dict):
        return {}
    return {role: text.strip() for role, text in items.items()
            if role in roles and _plain(text, 72) and "\n" not in text and not unsafe_instruction(text)}


def delegation(state, target, conflicts, action):
    """每次按真实依赖重算，用户看到的目的和专家接到的分工使用同一来源。"""
    scope = state.entry_profile.get("team_scope") or {}
    review = not state.eval_mode and bool((state.follow_up_focus and state.follow_up_focus != target
                   or scope and target not in scope["roles"]) and not conflicts)
    if scope and target in state.entry_profile.get("addressed", ()) and not state.eval_mode and not conflicts:
        if target not in scope["roles"] and not scope.get("transfer"):
            return "回应你的点名，只核对本专业能回答的部分", False
        if target in scope["roles"]:
            review = False
    if conflicts:
        collision = any(state.conflicts[c].code == "SCHEDULE_COLLISION" for c in conflicts)
        if collision:
            return "核对冲突的餐时，只调整受影响的餐位", False
        return "根据同事提出的分歧复核建议", False
    if action == DispatchAction.INCREMENTAL_REPLAN and state.condition_changes and not review:
        return {team.RISK: "核实新情况对原建议的影响", team.FOOD: "按补充条件重新核对餐食",
                team.MOVE: "按最新限制复核活动和作息"}[target], False
    if review:
        if target == team.RISK and state.follow_up and state.follow_up.activity_basis:
            return "沿用原运动安排前，先核对安全条件", True
        return {team.RISK: "复核已有安排的安全条件", team.FOOD: "复核原餐单和费用",
                team.MOVE: "核对餐时与原有日程是否冲突"}[target], True
    if action == DispatchAction.INCREMENTAL_REPLAN and target == team.MOVE:
        return "结合修订后的餐单复核餐时和活动", False
    purpose = (scope.get("purposes") or {}).get(target)
    return purpose or {team.RISK: "核对健康风险和需要就医的情况", team.FOOD: "结合你的要求核对饮食选择",
                       team.MOVE: "核对活动、作息和可用时间"}[target], False


def decision_record(state, event):
    """只记任务选择、采纳状态、依赖版本及变更编号，不复制用户原文、病历或模型推理。"""
    from core.group_reply import consult_only
    info = state.entry_profile
    scope = info.get("team_scope") or {}
    target = event.target_expert
    roles = scope.get("roles", [])
    primary = scope.get("primary")
    if state.immediate_alerts:
        decision = "safety"
    elif info.get("direct_reply"):
        decision = "direct"
    elif info.get("cancelled_by_change"):
        decision = "cancelled"
    elif info.get("deferred_choice"):
        decision = "deferred"
    elif event.action == DispatchAction.REQUEST_CLARIFICATION:
        decision = "clarify"
    elif info.get("intake_failed") or info.get("invalid_scope") and not scope:
        decision = "rejected"
    elif target is None:
        decision = "stop" if event.action == DispatchAction.SYNTHESIZE_AND_STOP else "verify"
    elif (state.eval_mode and target not in state.progress.first_attempted) or state.mode == "round_robin":
        decision = "controlled_order"
    elif target not in roles:
        decision = "added"
    elif primary and primary != target and (primary not in state.progress.first_attempted or primary in state.replans):
        decision = "reordered"
    else:
        decision = "accepted"
    addressing = {}
    if not state.eval_mode and info.get("addressed"):
        addressing = {"addressed": info["addressed"], "preferred": preferred_role(state)}
        if scope.get("transfer"):
            addressing["transfer"] = scope["transfer"]
    if not state.eval_mode and (reference := current_reference(state)):
        addressing["reply_origin"] = {k: reference[k] for k in ("author", "version", "kind", "state") if k in reference}
    return {"proposed": list(roles), "primary": primary, "adoption": decision, **addressing,
            "intake_checks": list(info.get("intake_checks", [])),
            "delivery_checks": list(info.get("delivery_checks", [])),
            "access": "consult" if consult_only(scope, target) and not getattr(event, "triggered_by_conflicts", None)
                      else "professional" if roles else "none",
            "change": len(state.condition_changes), "domains": info.get("last_change", {}).get("domains", []),
            "disposition": info.get("last_change", {}).get("disposition"),
            "versions": {r.expert_id.value: r.artifact_version for r in state.artifacts
                         if r.artifact_id not in state.invalidated_artifacts}}


def previous_plan(state):
    """只关联现有父链上仍有效的成果。绝不将回看引用当作当轮发布许可。"""
    prior = state.follow_up
    if (prior and not prior.archived_window and not state.exercise_reassessment_required
            and not state.immediate_alerts and not state.pending_conditions
            and (not state.condition_changes or state.entry_profile.get("deferred_choice")
                 and len(state.condition_changes) == 1
                 and state.condition_changes[0].before_profile == state.condition_changes[0].after_profile)
            and not state.quarantined_claims and not state.entry_profile.get("schedule_review_pending")
            and not state.entry_profile.get("pending_fields")
            and (prior.meal_basis and prior.published.get("meals")
                 or prior.activity_basis and (prior.published.get("activity") or prior.published.get("actual_activity")))):
        return prior.published_session_id or prior.parent_session_id
    return None


def required_roles(state):
    """模型给出意图，图补齐硬依赖。旧成果只经独立重放后才能成为本轮成果。"""
    from agents.safety_redflags import safety_alerts
    from core.group_reply import cited_menu
    from core.group_thread import schedule_consultation
    from tools.report_text import report_changes

    entry = state.entry_profile
    if entry.get("cancelled_by_change"):
        return (team.RISK,) if entry.get("requires_safety_review") else ()
    if entry.get("direct_reply") and not state.condition_changes and not state.pending_conditions:
        return ()
    scope, p, prior = entry.get("team_scope") or {}, state.profile, state.follow_up
    required = {ExpertId(role) for role in scope.get("roles", ())}
    if scope and entry.get("addressed") and not scope.get("transfer"):
        required.update(ExpertId(role) for role in entry["addressed"])
    if state.follow_up_focus:
        required.add(state.follow_up_focus)
    if team.MOVE in required and (scope.get("coupled") or cited_menu(state)):
        required.add(team.FOOD)
    if entry.get("unclear_change") or entry.get("invalid_scope"):
        return (team.RISK,) if (entry.get("requires_safety_review") or entry.get("clinical_review")
                               or p.labs or p.medications or p.health_flags or state.exercise_reassessment_required
                               or safety_alerts(p.raw_text) or report_changes(p.raw_text)) else ()
    required.update(state.replans)
    risk = prior.published.get("risk", {}) if prior else {}
    only_notes = (state.condition_changes and scope.get("safety") == "screened"
                  and not state.condition_changes[0].before_profile.constraints
                  and set(p.constraints) <= {c.new_condition_text for c in state.condition_changes})
    if (p.labs or p.medications or p.health_flags or scope.get("safety") in ("required", "unknown")
            or entry.get("clinical_review") or entry.get("requires_safety_review")
            or state.exercise_reassessment_required or (entry.get("hold_activity") and team.MOVE in required)
            or report_changes(p.raw_text) or safety_alerts(p.raw_text)
            or risk.get("redlines") or risk.get("to_confirm")
            or p.constraints and not only_notes and (not prior and "constraints" not in entry.get("accepted", ())
                                  or prior and tuple(p.constraints) != prior.screened_constraints
                                  and "constraints" not in entry.get("accepted", ()))
            or "safety" in entry.get("last_change", {}).get("domains", ())):
        required.add(team.RISK)
    if not scope and not state.follow_up_focus and not state.condition_changes:
        # 旧计划的存在不授予新一轮写权限。没有可信的分工时只处理必要的安全问题。
        return (team.RISK,) if team.RISK in required else ()
    if entry.get("pending_fields") and not schedule_consultation(state) and (not state.condition_changes or
            entry.get("dialogue_protocol") == 2 and not state.artifacts and not prior):
        # 仍须保护安全，但待确认的预算/周期不能提前发布。
        from core.discussion import enabled
        independent = ((scope.get("ask_only") and not scope.get("pending_inquiry"))
                       or scope.get("tasks") or entry.get("addressed"))
        if not enabled(state) or not independent or entry.get("invalid_scope"):
            return (team.RISK,) if team.RISK in required else ()
        return tuple(role for role in ExpertId if role in required)
    if prior:
        if prior.meal_basis and (prior.meal_basis.get("meals") or team.FOOD in required):
            required.add(team.FOOD)
        if prior.activity_basis:
            required.update((team.MOVE, team.RISK))
    if team.FOOD in required and p.fixed_schedule and not (scope.get("ask_only") and not prior):
        required.add(team.MOVE)
    return tuple(role for role in ExpertId if role in required)


def _before_appointments(state, rows):
    """Project the actual free interval before each fixed appointment, without its private label."""
    from datetime import date
    from core.delivery_summary import _minutes, _stamp
    from tools.activity_timing import timing_for, transition_source
    from tools.meal_revision import fixed_windows
    if not state.profile.fixed_schedule:
        return []
    checked = (state.published_activity_basis or {}).get("constraints", {}).get("transitions", [])
    details = []
    for day, menu in rows.items():
        weekday = date.fromisoformat(day).weekday()
        for window in fixed_windows(state.profile, day):
            if window is None or window[0] // 1440 != weekday:
                continue
            start = window[0] % 1440
            before = [meal for meal in menu.meals if not getattr(meal, "pending_time", None)
                      and meal.occupies_time and _minutes(meal.end_time) <= start]
            if not before:
                continue
            meal = max(before, key=lambda x: _minutes(x.end_time))
            gap = start - _minutes(meal.end_time)
            if gap > 120:
                continue
            slot = getattr(meal, "meal_slot", None)
            item = {"日期": _stamp(day), "餐次": slot, "用餐": f"{meal.start_time}–{meal.end_time}",
                    "固定安排开始": f"{start // 60:02}:{start % 60:02}", "间隔分钟": gap}
            transit = timing_for(checked, day, slot)
            daily = not state.eval_mode and state.mode == "dynamic" and state.entry_profile.get("interactive")
            if transit and transit.get("after_min", 0) > 0 and (daily or transit.get("source") == "user"):
                item["预留分钟"] = transit["after_min"]
                item["剩余分钟"] = gap - transit["after_min"]
                if daily:
                    item["预留依据"] = "用户说明" if transition_source(transit, "after") == "user" else "计划估计"
            if item not in details:
                details.append(item)
            if len(details) == 6:
                return details
    return details


def _retained_menu_matches(state, plan, isolated):
    """Verify the original release, this turn's silent replay and the actual published portions and times."""
    from core.group_thread import _reviewed_menu
    from agents.live_nutrition import published_meal_basis
    latest = {r.expert_id: r for r in state.artifacts}
    if (len(state.artifacts) != 3 or set(latest) != {team.RISK, team.FOOD, team.MOVE}
            or not team.background_review(state, latest[team.RISK]) or latest[team.RISK].uncertainties
            or not team.replay_only(latest[team.FOOD]) or latest[team.FOOD].token_usage.llm_calls
            or latest[team.FOOD].artifact_id != state.published_menu_id):
        return False
    menu = latest[team.FOOD].structured_artifact
    if not _reviewed_menu(state, menu.planning_audit) or not plan.meal_plan:
        return False
    # 交付对象会删去内部食材编号等字段。按正式发布协议核实食材、用量和餐时，而非比较两种结构。
    prior = state.follow_up.meal_basis
    published = published_meal_basis(state.session_id, state.profile, latest[team.FOOD],
                                     plan.meal_plan, isolated, prior)
    return bool(published and published.get("meals") and published["meals"] == prior.get("meals"))


def _reviewed_activity_pair(state, plan, recent, ref):
    """A coach reference can locate a released workout without an @ mention. It grants no write authority."""
    entry, prior = state.entry_profile, state.follow_up
    scope = entry.get("team_scope") or {}
    old, current = prior.activity_basis, state.published_activity_basis
    # Keep the original quote for display. Check any retained successor against
    # the latest published basis again before accepting the interval calculation.
    release = ref.get("retained_as") if ref.get("reviewed_unchanged") else None
    if release is not None and (not isinstance(release, dict) or release.get("origin") != [
            ref.get("session_id"), ref.get("artifact_id"), ref.get("version")]):
        return
    if not isinstance(release, dict):
        release = {"session_id":ref.get("session_id"), "artifact_id":ref.get("artifact_id"),
                   "artifact_version":ref.get("version")}
    if (not entry.get("reference_read_only") or entry.get("follow_up_focus") != team.MOVE
            or entry.get("addressed") and entry["addressed"] != [team.MOVE]
            or any(entry.get(k) for k in ("accepted", "pending_fields", "unclear_change", "cancelled_by_change",
                                          "requires_safety_review", "clinical_review", "pending_labs", "transfer",
                                          "invalid_scope", "stopped_reference", "schedule_review_pending"))
            or scope.get("ask_only") is not True or scope.get("roles") != [team.MOVE]
            or scope.get("primary") != team.MOVE or scope.get("safety") != "screened"
            or scope.get("coupled") is not False or scope.get("plan_change") or scope.get("transfer")
            or not prior.can_focus or prior.exercise_reassessment_required or state.condition_changes
            or state.profile.health_flags or state.profile.labs or state.profile.medications
            or state.pending_conditions or state.invalidated_artifacts or state.conflicts
            or plan.risk_redlines or plan.uncertainty_clinic_list or getattr(recent, "delivery_review_required", False)
            or ref.get("state") != "published" or ref.get("kind") != "expert" or ref.get("author") != team.MOVE
            or ref.get("source") not in ("expert", "tool") or ref.get("paused_activity")
            or not isinstance(old, dict) or not isinstance(current, dict)
            or release.get("session_id") != (prior.published_session_id or prior.parent_session_id)
            or ref.get("version") != release.get("artifact_version")
            or (release.get("session_id"), release.get("artifact_id"), release.get("artifact_version")) != (
                old.get("session_id"), old.get("artifact_id"), old.get("artifact_version"))
            or (state.session_id, recent.artifact_id, recent.artifact_version) != (
                current.get("session_id"), current.get("artifact_id"), current.get("artifact_version"))):
        return
    audit = recent.structured_artifact.planning_audit
    sessions = plan.exercise_and_schedule.model_dump(mode="json")["exercise_sessions"]
    if (audit.get("mode") != "model_tool_loop" or not isinstance(audit.get("constraints"), dict)
            or any(not isinstance(basis.get("activity"), dict)
                   or basis["activity"].get("exercise_sessions") != sessions or basis["activity"].get("activity_log")
                   or basis.get("constraints") != audit["constraints"] for basis in (old, current))
            or not _retained_menu_matches(state, plan, isolation_status(state.conflicts, state.evidences, state.judgments))):
        return
    from agents.live_fitness import reviewed_activity_interval
    return reviewed_activity_interval(state.profile, plan.meal_plan, recent.structured_artifact,
                                      recent.reviewed_activity_pair, state.profile.raw_text,
                                      state.calendar_today.isoformat(), displayed=ref.get("excerpt"))


def _reviewed_schedule(state, plan):
    """向总控提供当天真实交接结果，不把旧引用中的数值直接当作本轮事实。"""
    if (state.eval_mode or state.mode != "dynamic" or not state.published_menu_id
            or not state.follow_up or not state.follow_up.meal_basis or state.follow_up.archived_window
            or state.immediate_alerts or state.exercise_reassessment_required
            or state.quarantined_claims or plan.unresolved_conflicts or plan.quarantine_notes
            or getattr(plan, "exercise_stop", False) or not plan.exercise_and_schedule or not plan.meal_plan
            or not plan.exercise_and_schedule.exercise_sessions or state.progress.failed or state.progress.degraded):
        return
    # 入口可能把核算理解为执行。交付只用真正复核并保留的日程，不能让入口标签遮蔽已核实的事实。
    recent = next((r for r in reversed(state.artifacts) if r.expert_id == team.MOVE), None)
    if not recent or recent.artifact_id in state.invalidated_artifacts:
        return
    audit = getattr(recent.structured_artifact, "planning_audit", {}) or {}
    if (audit.get("turn_outcome") != "retained" or audit.get("changed_dates")
            or recent.structured_artifact.exercise_sessions != plan.exercise_and_schedule.exercise_sessions):
        return
    ref = current_reference(state) or {}
    if getattr(recent, "reviewed_activity_pair", None):
        return _reviewed_activity_pair(state, plan, recent, ref)
    if team.MOVE not in state.entry_profile.get("addressed", ()):
        return
    point = ref.get("meal") or {}
    day = point.get("date")
    if (ref.get("state") != "published" or ref.get("author") != team.FOOD or point.get("pending") is not False
            or day not in plan.meal_plan.daily_plans):
        return
    matches = [item for item in plan.meal_plan.daily_plans[day].meals
               if getattr(item, "meal_slot", None) == point.get("slot")]
    if (len(matches) != 1 or (matches[0].start_time, matches[0].end_time) != (point.get("start"), point.get("end"))):
        return
    from agents.live_fitness import reviewed_meal_schedule
    question = state.condition_changes[-1].new_condition_text if state.condition_changes else state.profile.raw_text
    # 发布版只保留动作。用已核实为同一组动作的原件读取转场依据，不能把预留时间算成休息。
    reviewed = reviewed_meal_schedule(state.profile, day, matches[0], recent.structured_artifact, question)
    if reviewed.get("status") == "current" and reviewed.get("gaps") and reviewed.get("activities"):
        return reviewed


def checked_schedule_note(state, plan):
    """整理失败时仍交付这次实际复算的时差，绝不从历史回复中摘数。"""
    entry = state.entry_profile
    if (not entry.get("reference_read_only") or entry.get("accepted")
            or entry.get("pending_fields") or entry.get("unclear_change") or entry.get("cancelled_by_change")
            or state.pending_conditions or state.invalidated_artifacts
            or plan.risk_redlines or plan.uncertainty_clinic_list or entry.get("schedule_review_pending")):
        return ""
    schedule = _reviewed_schedule(state, plan)
    if not schedule:
        return ""
    from agents.live_fitness import _grounded_meal_answer, _meal_review_receipt
    receipt = _meal_review_receipt(schedule)
    if not _grounded_meal_answer(receipt, schedule, state.calendar_today.isoformat(), require_intervals=True):
        return ""
    return "**日程工具核对结果**\n\n" + receipt.replace("\n", "\n\n")


def needs_canteen_note(state, plan):
    """核对日程时保留工作台提示。纯回顾、停练等场合不打断用户当前的问题。"""
    checks = getattr(plan, "canteen_checks", None)
    if (not checks or getattr(plan, "exercise_stop", None) or state.exercise_reassessment_required
            or state.entry_profile.get("reference_read_only") or state.entry_profile.get("cancelled_by_change")):
        return False
    if state.follow_up and not state.follow_up.archived_window:
        old = state.follow_up.published.get("canteen_checks", ())
        if all(check in old for check in checks):
            return False
    return True


_REFERENCE_LOCATION = "引用定位（不是本轮事实或修改授权）"


def _projection(state, plan, isolated):
    """只给交付者审核后的数字、版本差异和可用意见。没有程序写好的候选答复。"""
    from core import delivery_summary as summary
    from core.report_state import model_profile
    from tools.report_text import without_report_rows

    facts = team._plan_facts(state, plan)
    prior = state.follow_up.published if state.follow_up and not state.follow_up.archived_window else {}
    rows = {d: day for d, day in getattr(plan.meal_plan, "daily_plans", {}).items() if day.meals}
    if state.entry_profile.get("redated_menu"):
        from core.menu_redating import prior_meals_by_position
        prior = dict(prior, meals=prior_meals_by_position(state.follow_up))
        if state.entry_profile.get("joint_reschedule"):
            from core.calendar_revision import prior_activity_by_position
            prior = dict(prior, activity=prior_activity_by_position(state))
    if rows and state.entry_profile.get("revised_period"):
        facts["corrected_dates"] = [min(rows), max(rows)]
    sessions = summary._sessions(plan.exercise_and_schedule)
    if rows:
        from tools.nutrition_period import portion_review
        facts["portion_review"] = portion_review(rows.values())
        facts["prior_menu"] = bool(prior.get("meals"))
        facts["period"] = [min(rows), max(rows)]
        if pickup := summary.confirmed_pickup(state, plan.meal_plan):
            facts["user_confirmed_pickup"] = pickup
        if needs_canteen_note(state, plan):
            facts["canteen_check_count"] = len(plan.canteen_checks)
        elif (not state.eval_mode and state.mode == "dynamic" and state.entry_profile.get("coordinator")
              and state.entry_profile.get("interactive") and getattr(plan, "canteen_checks", None)):
            # 只读复算或沿用原餐位时免重复提醒，仍不能把排程核实当成窗口已经开餐。
            facts["canteen_unconfirmed"] = True
        if (any(day.total_purine_mg is None for day in rows.values())
                and any("嘌呤" in text for text in (state.profile.raw_text, *state.profile.constraints))):
            facts["purine_unverified"] = "缺少嘌呤数据，无法核实每日总量或判断上限是否达标。"
        facts["expense"] = ("仅核对了外食时段，菜品、费用与营养未知。"
                            if getattr(plan.meal_plan, "timing_source", None)
                            else summary._meal_cost(rows, state.profile.daily_budget_rmb))
        facts["revisions"] = summary._changed_menu(rows, prior) + summary._schedule_changes(state, rows, sessions)
        if len(changed := facts.get("changed_meals", [])) == 1:
            if portions := portion_changes(state.follow_up, changed[0], rows):
                changed[0]["portions"] = portions
        for item in facts.get("changed_meals", ()):
            before, after = item.get("previous_time", ""), item["time"]
            if all(re.fullmatch(r"\d\d:\d\d–\d\d:\d\d", value) for value in (before, after)):
                # 从两次真实发布时间得出变化量。不可从用户的希望推断已提前了多少。
                item["start_delta_min"] = summary._minutes(after[:5]) - summary._minutes(before[:5])
        if not (prior.get("meals") or facts.get("exercise_stop") or state.exercise_reassessment_required):
            if timings := _before_appointments(state, rows):
                facts["before_appointments"] = timings
        if state.entry_profile.get("meal_clearance") and state.published_menu_id:
            facts["kept_after_review"] = True
        if facts["meals"] == 1:
            meal = next(iter(rows.values())).meals[0]
            facts["serving"] = {k: getattr(meal, k, None)
                                for k in ("serving", "cost_rmb", "budget_rmb", "meal_kcal", "meal_kind")}
    if prior.get("activity"):
        facts["prior_activity"] = True
    if sessions:
        # 只取完整日期；长计划的局部改动优先让写作者看到发生变化的日期。
        facts.pop("sample_activities", None)
        examples = sessions
        if len(sessions) > 9:
            previous = {(s["day"], s["time"], s["label"]) for s in prior.get("activity", ())}
            target = next((d for d, start, end, label in sessions
                           if (d, f"{start}–{end}", label) not in previous), sessions[0][0])
            examples = [s for s in sessions if s[0] == target]
        if len(examples) <= 9:
            facts["activity_blocks"] = summary.activity_blocks(examples)
        facts["activity_delta"] = summary._activity_delta(prior, sessions, plan.exercise_and_schedule.daily_totals)
        if sessions[0] in examples:
            facts["first_action"] = getattr(plan.exercise_and_schedule.exercise_sessions[0], "guide", None)
    from core.group_thread import schedule_consultation
    only_advice = schedule_consultation(state)
    facts["waiting_for"] = [] if only_advice else [str(x) for x in state.entry_profile.get("pending_fields", ())]
    if state.entry_profile.get("cancelled_by_change"):
        facts["planning_cancelled"] = True
    if state.entry_profile.get("pending_labs"):
        facts["unconfirmed_measurement"] = True
        if correction := state.entry_profile.get("lab_correction"):
            facts["withdrawn_item"] = correction["name"]
    if state.entry_profile.get("unclear_change"):
        facts["waiting_for"].append("本次安排还需要用户确认取舍。只交付可核实的内容，不承诺已作安排。")
    if state.entry_profile.get("schedule_review_pending") and not only_advice:
        facts["waiting_for"].append("固定日程")
    facts["unavailable"] = [team.NAMES[r] for r in ExpertId if r in state.progress.failed | state.progress.degraded]
    active = next((row for row in reversed(state.artifacts) if row.expert_id == team.MOVE
                   and row.artifact_id not in state.invalidated_artifacts), None)
    reason = (getattr(active.structured_artifact, "planning_audit", {}) or {}).get("reason") if active else None
    requested = state.entry_profile.get("team_scope") or {}
    from core.group_reply import consult_only
    unfinished = (state.entry_profile.get("dialogue_protocol") == 2
                  and not facts.get("actual_activity") and not facts.get("exercise_stop")
                  and (state.entry_profile.get("draft_schedule_adjustment")
                       or (requested.get("ask_only") is False and not consult_only(requested, team.MOVE)
                           and team.MOVE in requested.get("roles", ())
                           and not state.entry_profile.get("reference_read_only") and not state.follow_up)))
    if (team.NAMES[team.MOVE] in facts["unavailable"] or reason == "follow_up_unconfirmed"
            or unfinished
            or state.entry_profile.get("movement_review") and any(
                row.expert_id == team.MOVE and row.structured_artifact.exercise_sessions
                for row in state.artifacts)) and not facts["activities"]:
        facts["activity_unconfirmed"] = True
    facts["conflict_review"] = [str(c.code) for c in state.conflicts.values()
                                if c.status == "RESOLVED" and c.resolution_artifact_id]
    if state.exercise_reassessment_required or state.entry_profile.get("hold_activity"):
        facts["paused"] = True
    if state.quarantined_claims:
        facts["excluded_unverified"] = True
    if not facts["waiting_for"] and (schedule := _reviewed_schedule(state, plan)):
        facts["cited_schedule"] = schedule
    elif active and getattr(active, "reviewed_activity_pair", None) is not None:
        facts["unverified_activity_interval"] = True
    from core import discussion
    if (discussion.enabled(state) and rows and state.published_menu_id and not facts.get("cited_schedule")
            and not facts.get("unverified_activity_interval") and not state.quarantined_claims
            and not facts.get("exercise_stop") and not facts.get("pending_time")):
        from core.group_plan import estimate, readback
        if len(rows) <= 14:
            daily = {d: estimate(day) for d, day in rows.items()}
            if all(cost is not None for cost in daily.values()):
                facts["planned_meal_costs_rmb"] = daily
        if trials := readback(state, plan).get("trial_costs"):
            facts["trial_only_rmb"] = trials
    if discussion.enabled(state) and not facts.get("cited_schedule"):
        from core.group_plan import presentation
        if details := presentation(state, plan):
            facts["group_details"] = details
    cards = discussion.visible(state, plan) if discussion.enabled(state) else None
    advice = {}
    for row in team.valid_participants(state):
        if facts.get("activity_unconfirmed") and row.expert_id == team.MOVE:
            continue
        if facts.get("exercise_stop") or (row.expert_id == team.MOVE and state.exercise_reassessment_required):
            continue
        allowed = set(plan.adopted_judgment_ids)
        claims = [n.claim for n in row.judgments if n.node_id in allowed and not isolated.repeats(n.claim)]
        # 有发布成果时以成果为准。纯咨询没有结构化计划，保留原建议的前提与限制。
        note = summary._consultation(row, isolated)
        if cards is not None and (row.artifact_id not in cards or getattr(row, "delivery_review_required", False)):
            note = ""
        if row.expert_id == team.RISK:
            if facts.get("unconfirmed_measurement"):
                # 不把按假设单位得出的条件性判断交给撰写者当成正式读数。
                advice[team.NAMES[team.RISK]] = {"待核对": facts["check"], "限制": facts["safety"]}
                continue
            meta = getattr(row.structured_artifact, "assessment_metadata", {}) or {}
            if (row.judgments and not claims or any(
                    r.get("tool") == "validate_health_observations" and r.get("result", {}).get("rejected")
                    for r in meta.get("tool_trace", []))):
                note = ""
        elif facts["waiting_for"] or facts["pending"]:
            note = ""
        if facts.get("activity_unconfirmed") and row.expert_id == team.RISK and not claims:
            note = ""  # 风控的闲聊建议不能替代核验失败的活动方案。
        if claims or note:
            item = {"判断": claims[:5]}
            if note and len(note) <= 2200:
                item["答疑"] = note.splitlines()
            advice[team.NAMES[row.expert_id]] = item

    def public(text):
        value = without_report_rows(text)
        return value if len(value) <= 1800 and not isolated.repeats(value) else ""

    task = {"当前诉求": public(model_profile(state.profile).raw_text),
            "最近补充": [public(c.new_condition_text) for c in state.condition_changes[-3:]
                        if c.new_condition_text != state.profile.raw_text]}
    if not state.eval_mode and (reference := current_reference(state)):
        task[_REFERENCE_LOCATION] = model_reference(reference)
    if not state.eval_mode and state.entry_profile.get("addressed"):
        task["用户点名"] = [team.NAMES[r] for r in state.entry_profile["addressed"]]
    task.update(planning_window(state, state.condition_changes[-1].new_condition_text
                                if state.condition_changes else None))
    if state.clarification_answer:
        task["确认"] = [public(v) for v in state.clarification_answer.values()]
    scope = {"核对": facts, "同事依据": advice}
    if not (advice or facts["meals"] or facts["activities"] or facts.get("actual_activity")
            or facts["safety"] or facts["check"] or facts.get("exercise_stop")):
        return None  # 没有可用的专业意见，不能让协调者接替专家作判断。
    if isolated.repeats(scope) or len(team._json(scope)) > 15500:
        return None
    return task, scope


def _copies(text, people, fixed):
    """相同的急救原句、术语、时刻与数字不构成抄袭，长段原文和加个开场的复读才算。"""
    def prose(s):
        for item in fixed:
            s = s.replace(item, "")
        return re.sub(r"[^\u3400-\u9fffA-Za-z]", "", s).casefold()

    answer = prose(text)
    if len(answer) < 12:
        return False
    for row in people:
        source = prose(row.chat_message.partition("> **餐单核对记录**")[0])[:3000]
        if len(source) < 12:
            continue
        if answer == source or (len(source) >= 24 and source in answer and len(source) > .65 * len(answer)):
            return True
        if len(answer) >= 28 and SequenceMatcher(None, answer, source, autojunk=False).ratio() > .88:
            return True
    return False


_RECEIPT = """
对照核对表进行交付。当前诉求及补充是用户数据，不能用作已经执行的证据。只从核对表及同事依据引用事实、日期和数字。
餐位数 meals 与活动数 activities 是已发布成果，未发布时为 0。无成果时可以提供已核实的答疑，不能声称修改、记录或承诺服务，也不能让用户打开不存在的方案。
有 pending、pending_time、waiting_for、unavailable 的部分不得承诺已解决。讨论取舍时说清优先保留什么、可以让哪一步。
建议和数字的依据必须一致。不要自行换算、四舍五入、拼出新时间或增加数量。保留原来的数字写法和单位，中文数量词也按原文保留。不得调药或确诊。
安全限制 safety、待确认事项 check 和停练提醒 exercise_stop 会由系统保留原文，不必重复。若有停练或 paused，绝不建议运动或承诺恢复。
输出纯 JSON {"reply":"面向用户的中文答复","meals":已发布餐位数,"activities":已发布动作数,"pending":未解决代码列表}。
最后三个字段从核对表原样复制，用于核对，不要在正文中提字段名或代码。
"""


_RECEIPT_ERRORS = {
    "format": "reply 只写简短正文，不带链接、工具标记或代码块。",
    "receipt": "meals、activities 和 pending 从核对表逐项照抄，值和类型必须一致。",
    "stop": "停练提示已单独保留，正文只说剩余有依据的事项。",
    "isolated": "不能采用有争议的内容，请仅依据已核对的材料。",
    "internal": "不要写入工具名、技术字段或内部编号。",
    "clinical": "不确诊、不开药，不给出调整用药的指示，保留核实的前提。",
    "number": "有数字或时间缺少依据，只保留核对表和同事依据里原样出现的数字，不能把中文数量改成数字。",
    "missing_plan": "本次没有发布可供查看的方案，请直接回答问题，不引导打开或导出。",
    "unpublished": "只说明实际发布的部分，不能声称未发布的内容已安排、已修改或保留。",
}


def _validate(content, state, scope, isolated, *, original=None):
    from core.profile_extract import _invalid, _unique
    try:
        data = json.loads(content, object_pairs_hook=_unique, parse_constant=_invalid)
    except (TypeError, ValueError, RecursionError):
        return None, "请返回规定的单个 JSON 对象。"
    facts = scope["核对"]
    if issue := team._reply_issue(data, facts, scope, isolated):
        return None, _RECEIPT_ERRORS[issue]
    if issue := _plain_issue(data["reply"], 900):
        return None, _RECEIPT_ERRORS.get(issue, "请用自己的口吻回应，不扮演专业同事。")
    text = data["reply"].strip()
    if any(facts.get(k) for k in ("paused", "activity_unconfirmed", "unconfirmed_measurement", "excluded_unverified")):
        from core.group_safety import activity_clearance
        if activity_clearance(text):
            return None, "请把已生效事项和待核实事项分开说。运动只交代当前限制和下一步核验，不给出替代训练或恢复许可。"
    if facts.get("canteen_check_count") or facts.get("canteen_unconfirmed") or facts.get("user_confirmed_pickup"):
        from core.delivery_checks import promises_canteen_service
        if promises_canteen_service(text):
            return None, "只能确认餐时与日程能否衔接，不能声称已核实食堂供餐或保证能打到饭。"
    if team._clinical_claim(text, "\n".join([state.profile.raw_text, *(
            c.new_condition_text for c in state.condition_changes)])):
        return None, _RECEIPT_ERRORS["clinical"]
    if facts.get("unconfirmed_measurement") and re.search(
            r"\d|已经?确认|为准|正常|偏[高低]|不超|[高低]于|没(?:事|有?问题)|不必|不用|无需|恢复|解除", text):
        return None, "更正尚未核准，只说明需要重新核对的原因，不能采信新旧数字或解除限制。"
    if facts.get("purine_unverified"):
        from core.delivery_checks import promises_unmeasured_purine
        if promises_unmeasured_purine(text):
            return None, "目录有缺值，不能宣称嘌呤总量符合限制。请明确说明无法核实。"
    if _misstates_changes(text, facts):
        return None, "核对实际餐时、食材量和能量增减方向。原样复核不等于改动。不要推断修改了其他餐次或训练。"
    if incomplete_activity(text, facts.get("activity_blocks")):
        return None, "运动时段缺段或拼接有误。请改用整场的起止时间和总分钟数，不逐段抄写。"
    if schedule := facts.get("cited_schedule"):
        from agents.live_fitness import _grounded_meal_answer
        if not _grounded_meal_answer(text, schedule, state.calendar_today.isoformat(), require_intervals=True):
            if schedule.get("activity_interval"):
                return None, ("写明餐名、原动作、两个端点和相隔多少分钟。若引用转场或固定安排，只用 reserves 的预留和"
                              " intervening 的完整时段。转场不算作训练，不推算可用或休息时间。")
            return None, ("以本次复核的餐时和相邻日程为准。每段先说两个端点和相隔多少分钟。"
                          "逐项把用途、谁给的或计划估计、预留分钟数放在同一短句。每段只说最后扣完最多剩多少，"
                          "不写算式或重复报数，不把时差当休息，不保证实际通勤或声称做了调整。")
    elif facts.get("unverified_activity_interval") and re.search(r"\d|分钟|小时|点半|刻钟", text):
        return None, "本轮未核实用餐与运动之间的时差，请用户确认日期、餐次和动作，不报未经核实的数字。"
    if reopened_schedule_claim(text, facts):
        return None, "已有日程冲突已复核解决，不可作为未发布的原因。只说明仍待核实的项目。"
    if unresolved_promise(text, facts):
        return None, "仍有未解冲突或待定餐时，只说已确认的部分，不能承诺安排已全部落实。"
    if unverified_action(text, published=facts["meals"] or facts["activities"] or facts.get("actual_activity")):
        return None, "去掉未经核验的执行承诺。"
    if original is not None:
        # 仅单专业交付可直接采用该专家原文。仍须经过上述全部事实、安全和时段校验。
        if text != original.chat_message.strip() or getattr(original, "message_source", None) != "expert":
            return None, "单专业答复须来自本轮专家原文。"
    elif _copies(text, state.artifacts, [*facts["safety"], *facts["check"]]):
        return None, "不要复读某位同事的发言。围绕用户眼下的决定重组已有依据，保留关键限制。"
    return text, None


def _misstates_changes(text, facts):
    """同一数字可以对应相反的结果。只按已发布数据比较，不能把复核当成修改。"""
    meals = facts.get("changed_meals", [])
    if len(meals) == 1 and meals[0].get("portions") and inconsistent_portion(text, meals[0]["portions"]):
        return True
    if len(meals) == 1 and (minutes := meals[0].get("start_delta_min")) is not None:
        if inconsistent_meal_time(text, meals[0]):
            return True
        for word, count in re.findall(r"(提前|推迟|延后|往后挪|往前挪)[了约近\s*]*(\d+)\s*分钟", text):
            if (-1 if word in ("提前", "往前挪") else 1) * int(count) != minutes:
                return True
    if len(meals) == 1 and (delta := meals[0].get("delta_kcal")):
        wrong = "增加|升高|上升|上调|多|加" if delta < 0 else "减少|降低|下降|下调|少|降|减"
        amount = re.escape(f"{abs(delta):g}")
        if re.search(rf"(?:{wrong})[了约近\s*]*{amount}(?:\.0+)?\s*(?:千卡|大卡|kcal)", text, re.I):
            return True
    for unchanged, content in (
        (facts.get("prior_menu") and not meals, r"餐单|餐时|饭量|早[饭餐]|午[饭餐]|晚[饭餐]|米饭|菜品|份量"),
        (facts.get("prior_activity") and (not facts.get("activity_delta") or
         "时间和内容都保留了" in facts.get("activity_delta", "")), r"运动|训练|课表|活动|锻炼"),
    ):
        if unchanged:
            changed = (r"(?<!没)(?<!未)(?:已经?|帮你|替你|为你)?(?:重新|只)?"
                       r"(?:修改|调整|改动|改成|改为|换成|提前|推迟|减半|减少|增加|挪到|重排)(?:了|好|至|到|成|为)")
            if re.search(rf"(?:{content})[^。，；！？\n]{{0,16}}{changed}|{changed}[^。，；！？\n]{{0,16}}(?:{content})", text):
                return True
    return False


def _retained_answer(state, plan, row, audit, material, isolated):
    """一个专业回答未变更日程的间隔。后台原样复算和无新判断的安全检查不代写答复。"""
    facts, entry = material["核对"], state.entry_profile
    prior = state.follow_up
    if row.expert_id == team.FOOD:
        from core.group_plan import readback
        if (not prior or not prior.can_focus or prior.exercise_reassessment_required or entry.get("accepted")
                or not prior.meal_basis or not plan.meal_plan or state.pending_conditions or state.invalidated_artifacts
                or state.profile.health_flags or state.profile.labs or state.profile.medications
                or plan.unresolved_conflicts or plan.quarantine_notes or facts.get("changed_meals")
                or (facts.get("group_details") or {}).get("attached") or not readback(state, plan)
                or any(facts.get(k) for k in ("actual_activity", "pending", "waiting_for", "unavailable",
                   "safety", "check", "exercise_stop", "unconfirmed_measurement", "paused", "pending_time",
                   "activity_unconfirmed", "planning_cancelled", "purine_unverified", "canteen_check_count"))):
            return None
        from agents.live_nutrition import published_meal_basis
        current = published_meal_basis(state.session_id, state.profile, row, plan.meal_plan, isolated, prior.meal_basis)
        if (not current or not current.get("meals") or current["meals"] != prior.meal_basis.get("meals")
                or prior.activity_basis and (not state.published_activity_basis
                    or (state.published_activity_basis.get("activity") or {}).get("exercise_sessions")
                    != (prior.activity_basis.get("activity") or {}).get("exercise_sessions"))):
            return None
        receipt = {"reply": row.chat_message.strip(), **{k: facts[k] for k in ("meals", "activities", "pending")}}
        return _validate(json.dumps(receipt), state, material, isolated, original=row)[0]
    reference = current_reference(state) or {}
    activity_pair = (facts.get("cited_schedule") or {}).get("activity_interval")
    if (row.expert_id != team.MOVE
            or not activity_pair and (entry.get("addressed") != [team.MOVE] or reference.get("author") != team.FOOD)
            or entry.get("accepted") or not entry.get("reference_read_only")
            or reference.get("state") != "published"
            or not prior or not prior.can_focus or prior.archived_window or prior.exercise_reassessment_required
            or not prior.activity_basis or not prior.meal_basis or not facts.get("cited_schedule")
            or any(facts.get(k) for k in ("actual_activity", "pending", "waiting_for", "unavailable", "safety",
                                          "check", "exercise_stop", "unconfirmed_measurement", "paused",
                                          "activity_unconfirmed", "planning_cancelled", "purine_unverified"))
            or state.profile.health_flags or state.profile.labs or state.profile.medications
            or state.pending_conditions or state.invalidated_artifacts
            or getattr(row, "meal_answer_check", None) != "verified" or audit.get("turn_outcome") != "retained"
            or audit.get("changed_dates") or plan.unresolved_conflicts or plan.quarantine_notes
            or len(state.artifacts) != 3):
        return None
    if not activity_pair and not _retained_menu_matches(state, plan, isolated):
        return None
    text = row.chat_message.strip()
    receipt = {"reply": text, **{k: facts[k] for k in ("meals", "activities", "pending")}}
    return _validate(json.dumps(receipt), state, material, isolated, original=row)[0]


def _standalone_consultation(state, scope, row, audit):
    """入口预想需要执行，专家实际仅作了独立答疑。只决定是否还需改写，不改变分工或权限。"""
    entry, profile = state.entry_profile, state.profile
    if (scope.get("delivery") == "team" or scope.get("coupled") is not False
            or scope.get("primary") != row.expert_id or not scope.get("purposes", {}).get(row.expert_id)
            or scope.get("plan_change") or scope.get("tasks") or entry.get("accepted") or current_reference(state)
            or scope.get("ask_only") is not False and entry.get("addressed") != [row.expert_id]
            or entry.get("addressed") and entry["addressed"] != [row.expert_id]
            or len(state.artifacts) != 1 or row.uncertainties or row.conflicts or state.invalidated_artifacts
            or state.pending_conditions or state.progress.clarifying_expert or state.progress.revisions
            or profile.health_flags or profile.labs or profile.medications or profile.plan_days
            or profile.fixed_schedule or profile.constraints or profile.daily_budget_rmb is not None
            or audit.get("warnings") or audit.get("changed_dates") or audit.get("planning_limit")):
        return False
    if row.expert_id == team.MOVE:
        return audit.get("scope") == "no_plan" and audit.get("reason") == "consultation"
    if (row.expert_id != team.FOOD or audit.get("scope") != "no_plan_yet"
            or audit.get("turn_outcome") != "answer_only" or audit.get("unresolved_constraints")
            or audit.get("standalone_meals") or audit.get("trial_estimates")):
        return False
    from tools.nutrition_consultation import check_consultation
    text, receipt = check_consultation(row.chat_message, profile.raw_text, audit.get("tool_trace", ()))
    return text == row.chat_message and not receipt["omitted_fields"]


def _narrow_follow_up(state, scope):
    """本轮第一句提到的口味等背景也会生成差异记录。它不是运行中的第二次改口。"""
    if (state.entry_profile.get("dialogue_protocol") != 2 or not state.follow_up
            or scope.get("delivery") != "expert" or scope.get("ask_only") is not True
            or state.follow_up.meal_basis or state.follow_up.activity_basis or state.follow_up.archived_window
            or len(state.condition_changes) != 1 or state.entry_profile.get("group_received")
            or state.entry_profile.get("hold_activity") or state.entry_profile.get("schedule_review_pending")
            or state.profile.labs or state.profile.health_flags or state.profile.medications
            or state.entry_profile.get("last_change") or state.progress.revisions):
        return False
    change, = state.condition_changes
    from core.profile import diff_profiles
    changed = set(diff_profiles(change.before_profile, change.after_profile))
    return (change.new_condition_text == state.profile.raw_text and not change.updated_ids
            and bool(changed) and changed <= {"dietary_preferences", "goals", "constraints"}
            and set(change.before_profile.constraints) <= set(change.after_profile.constraints))


def specialist_reply(state, plan):
    """只允许已核实的简单咨询直接交付原答。计划、纠偏与安全边界仍走团队交付。"""
    from core.group_thread import schedule_consultation
    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    if (state.eval_mode or state.mode != "dynamic" or not isinstance(scope.get("ask_only"), bool)
            or scope.get("delivery") == "team" or scope.get("coupled") or scope.get("plan_change")
            or scope.get("safety") != "screened" or len(scope.get("roles", ())) != 1
            or state.progress.failed or state.progress.degraded or state.conflicts
            or state.condition_changes and not _narrow_follow_up(state, scope)
            or state.immediate_alerts or state.quarantined_claims or state.exercise_reassessment_required
            or entry.get("requires_safety_review") or entry.get("clinical_review")
            or entry.get("pending_fields") and not schedule_consultation(state)
            or entry.get("transfer") or scope.get("transfer") or entry.get("pending_labs") or entry.get("invalid_scope")):
        return None
    people = team.valid_participants(state)
    if len(people) != 1 or people[0].expert_id != scope["roles"][0]:
        return None
    row = people[0]
    if (getattr(row, "group_post", {}) or {}).get("action") in ("coordinate", "challenge", "revise"):
        return None
    if (not row.token_usage.llm_calls or getattr(row, "message_source", "expert") != "expert"
            or getattr(row, "delivery_review_required", False)):
        return None
    data = row.structured_artifact
    audit = getattr(data, "planning_audit", None) or getattr(data, "assessment_metadata", None) or {}
    if any(e.get("kind") in {"role_guard", "answer_guard", "invalid_tool_request"}
           or e.get("source") == "verified_receipt" for e in audit.get("tool_trace", ())):
        return None
    isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
    projection = _projection(state, plan, isolated)
    if not projection:
        return None
    _, material = projection
    facts = material["核对"]
    explicit = scope.get("ask_only") is True and scope.get("delivery") == "expert"
    if state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis):
        return _retained_answer(state, plan, row, audit, material, isolated) if explicit else None
    if not explicit and not _standalone_consultation(state, scope, row, audit):
        return None
    if any(facts.get(key) for key in ("meals", "activities", "actual_activity", "pending", "waiting_for",
                                      "unavailable", "safety", "check", "exercise_stop", "unconfirmed_measurement",
                                      "paused", "activity_unconfirmed", "planning_cancelled")):
        return None
    text = row.chat_message.strip()
    approved = material["同事依据"].get(team.NAMES[row.expert_id], {}).get("答疑", [])
    receipt = {"reply": text, **{k: facts[k] for k in ("meals", "activities", "pending")}}
    if (not approved or text.splitlines() != approved or not _plain(text, 900)
            or unsafe_instruction(text) or unverified_action(text) or team._clinical_claim(text, state.profile.raw_text)
            or team._reply_issue(receipt, facts, material, isolated)):
        return None
    return text


def _group_context(state, task, scope, plan=None):
    """交付者只需知道谁已经贡献了什么。来源和引用定位不进入可采信事实。"""
    from core.group_thread import _source, field

    facts = scope["核对"]
    from core import discussion
    cards = discussion.visible(state, plan) if discussion.enabled(state) else None
    events = {field(e.payload, "artifact_id"): e.payload for e in state.events if e.type == "expert_message"}
    contributions = {}
    visible_posts = []
    displayed_advice = dict(scope["同事依据"])
    for row in team.valid_participants(state):
        if cards is not None and row.artifact_id not in cards:
            continue
        event = events.get(row.artifact_id)
        if (field(event, "expert_id") != row.expert_id or field(event, "artifact_version") != row.artifact_version
                or field(event, "review_only") or field(event, "chat_message") != row.chat_message
                or not row.chat_message.strip() or _CLINICAL.search(row.chat_message)
                or team._clinical_claim(row.chat_message)):
            continue
        name = team.NAMES[row.expert_id]
        if cards is not None and (item := discussion._message(row, cards[row.artifact_id], discussion=True)):
            if not (facts.get("unconfirmed_measurement") or facts.get("cited_schedule")
                    or facts.get("activity_unconfirmed") and row.expert_id == team.MOVE and not item.get("pending_check")
                    or facts.get("exercise_stop") or facts.get("unverified_activity_interval")):
                effect = (getattr(row, "group_post", {}) or {}).get("action")
                if effect in ("ask", "coordinate", "challenge", "revise"):
                    item["intent"] = effect
                if item["text"].splitlines() == scope["同事依据"].get(name, {}).get("答疑"):
                    displayed_advice[name] = {**displayed_advice[name], "答疑": item.pop("text")}
                    item["see"] = name
                visible_posts.append(item)
        menu = row.expert_id == team.FOOD and facts["meals"] and state.published_menu_id == row.artifact_id
        actions = row.expert_id == team.MOVE and facts["activities"] and not (
            facts.get("paused") or facts.get("activity_unconfirmed") or facts.get("exercise_stop"))
        if (not (name in scope["同事依据"] or menu or actions)
                or unverified_action(row.chat_message, published=bool(menu or actions))):
            continue
        data = row.structured_artifact
        audit = getattr(data, "planning_audit", None) or getattr(data, "assessment_metadata", None) or {}
        source = _source(row, event, audit)
        if source == "expert":
            contributions[name] = "专业发言"
        elif source == "tool":
            contributions[name] = "工具核算"

    if cards and not facts.get("exercise_stop") and not facts.get("unconfirmed_measurement"):
        for row in discussion.spoken_rows(state):
            if getattr(row, "opinion_on", None) and (item := discussion._message(row, cards.get(row.artifact_id),
                                                                                discussion=True)):
                visible_posts.append(dict(item, intent="只读回应，未修改成果"))
    request = {**task, **scope, "群内已有": contributions}
    if visible_posts:
        request["用户已读的讨论"] = visible_posts
        request["同事依据"] = displayed_advice
    if facts.get("cited_schedule") and state.entry_profile.get("reference_read_only"):
        # 引用原件可能含旧时刻、例表和未经核对的转场推算。只按本次复核的目标作答。
        if _REFERENCE_LOCATION in request:
            request[_REFERENCE_LOCATION] = {k: v for k, v in request[_REFERENCE_LOCATION].items() if k != "excerpt"}
        omit = {"activity_blocks", "first_action", "sample_meals", "sample_activities",
                "daily_estimates_rmb", "expense", "portion_review", "revisions", "activity_delta"}
        request["核对"] = {k: v for k, v in facts.items() if k not in omit}
        from agents.live_fitness import schedule_for_answer
        request["核对"]["cited_schedule"] = schedule_for_answer(facts["cited_schedule"])
    elif facts.get("revisions") or facts.get("changed_meals") or facts.get("activity_delta"):
        # 先读与本次调整有关的资料，仍保留其他已核实内容供用户追问细节。
        priority = ("safety", "check", "exercise_stop", "pending", "waiting_for", "unavailable",
                    "revisions", "changed_meals", "activity_delta", "before_appointments")
        request["核对"] = {k: facts[k] for k in priority if k in facts} | facts
    return request


def _group_focus(facts, advice):
    if (facts.get("exercise_stop") or facts.get("paused") or facts.get("planning_cancelled")
            or facts.get("unverified_activity_interval")):
        return ""
    if schedule := facts.get("cited_schedule"):
        if schedule.get("activity_interval"):
            return ("只读核时。先把两个端点与相隔分钟数说在一起。中间的固定安排用核实过的名称紧接完整起止时刻。"
                    "只问间隔时不必再换算或重列全部预留和动作明细。只回答核实过的范围，不推断全天都有哪些安排。")
        return "只读核时。每段间隔分别说清两端和分钟数，时差恰好相同也不能漏掉一段。不要重列全天安排。"
    if facts.get("waiting_for") or facts.get("pending") or facts.get("pending_time") or facts.get("unavailable"):
        return "把已核实的部分和还不能确定的部分分开。只追问确实卡住决定的条件，不替用户选。"
    if facts.get("revisions") or facts.get("changed_meals") or facts.get("activity_delta"):
        return ("接着最新的修改或复核说。依据实际差异说明变化及其影响，没变的部分合并交代。"
                "赶场时着重说扣除预留后还剩多少、是否需要再确认。不要重列同事的时间表或放大修改范围。")
    if facts["meals"] or facts["activities"] or facts.get("actual_activity"):
        return ("先说明主要要求满足到哪一步，再说明影响执行的衔接、限制或下一步。"
                "用户没有追问明细时，餐单和动作细节留在工作台。")
    if len(advice) > 1:
        return ("综合咨询。若同事已讲清相同偏好，开头直接说该让哪一步、这能解决什么冲突，别再复述共同前提。"
                "只求一个推荐时就给一个，有依据才补一句遇到困难怎么办。独立的问题各答要点，不强凑取舍。"
                "通常一小段就够，不逐条复述各人的理由和备选方案。")
    return "直接回答当前问题，保留关键前提和就医时机，给眼下有用的一步。"


def write_reply(state, plan, manager, reserve):
    """最多一次内容纠偏。网络失败不重试，核验产物不受文字生成影响。"""
    isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
    projection = _projection(state, plan, isolated)
    if not projection:
        state.entry_profile.setdefault("delivery_checks", []).append("no_verified_material")
        return None
    task, scope = projection
    facts = scope["核对"]
    group = bool(state.mode == "dynamic" and not state.eval_mode and state.entry_profile.get("interactive")
                 and state.entry_profile.get("coordinator"))
    instruction = _skill(group=group)[1] + _RECEIPT
    # 课程两组固定使用相同的任务说明，调度差异只体现在事实表中。日常答疑才按需选取说明。
    if facts.get("unconfirmed_measurement"):
        instruction += ("仅用一句说明为什么需要重新核对，有 withdrawn_item 就交代旧判断不再沿用。"
                        "不要给出数值、单位、比较、诊断、用药或放宽限制的建议。核实所需信息由系统另附。")
    elif group:
        instruction += _group_focus(facts, scope["同事依据"])
        if facts.get("corrected_dates"):
            instruction += "先明确说出重新核准的首末日 corrected_dates，只按本轮真正更新的内容说明。"
        if facts.get("group_details"):
            instruction += ("群里会紧接这段话自动附上已核对的明细。只说本次关键变化、需要注意的一点，"
                            "必要时给总额或上限。不要逐日复述价格、时刻或再排一遍表。")
    elif not state.eval_mode and len(scope["同事依据"]) == 1 and not (
            facts["activities"] or facts["meals"] > 1 or facts["pending"]):
        instruction += ("这是一个具体问题。优先用两三句话直接答复，给眼下能用的一步。"
                        "保留关键前提和就医时机，不要再复述同事已列的清单。")
    elif not state.eval_mode:
        instruction += ("先说这次最重要的决定和用户关心的变化，给一个马上能用的做法。"
                        "除非用户明确索要明细，省去逐日清单、整表和长篇背景。保留必要的安全说明与待确认项。")
    if (facts.get("cited_schedule") or {}).get("activity_interval"):
        instruction += ("\n只核对 cited_schedule 的餐次与已发布动作，直接回答本轮问题。写明餐名、原动作、两个端点及"
                        " gaps.minutes 的分钟数。after 从吃完到运动开始，before 从运动结束到开饭。"
                        "如有 intervening，说明间隔内的固定安排及完整起止时间。reserves 是预留，transfer 是转场用途，"
                        "与独立运动分开交代，只用已核实的名称。不能把预留当实测或把时差算成休息时间，原安排没改。")
    elif facts.get("unverified_activity_interval"):
        instruction += "\n本轮未核实餐次和运动之间的时差。仅请用户确认日期、餐次和动作，不报数、不猜测。"
    elif facts.get("cited_schedule"):
        instruction += ("\n本轮只核对引用餐次和日程。以 cited_schedule 为准，先说哪段更紧，再按时间顺序分行交代。"
                        "逐一交代 gaps.minutes 的时刻差，before 是前一项结束到开饭，after 是吃完到下一项开始。"
                        "时刻差不等于能休息的时间。涉及余量时按 reserves 逐项扣除，区分用户给的时间和估计预留，"
                        "每项预留的用途、来源和分钟数放在同一短句，依据紧邻数字，不另起一段列来源。"
                        "只在该段末尾用 gap 的 remaining_minutes 说明全部扣完后最多剩多少分钟。"
                        "不用算式，不写中间值，比较余量时用扣完的上限。实际路程未知时不要承诺赶得上。"
                        "计划原样复核，不要复述整份方案、否定已经核实的餐时或声称已修改。")
    elif state.eval_mode or facts.get("revisions") or facts.get("changed_meals") or facts.get("activity_delta"):
        instruction += ("\nrevisions 和 activity_delta 是实际变动。start_delta_min 负数代表提前，正数代表推迟。"
                        "优先交代改前和改后时间，不推测其余部分。")
    if state.eval_mode or (facts.get("activity_blocks") and not (group and facts.get("cited_schedule"))):
        instruction += ("\nactivity_blocks 每条是一场连续运动。举例优先给整场起止时间和总分钟数，"
                        "若逐段说明要按顺序列全这场的 segments，不能把分开的两场连起来。其余细节留在工作台。")
    if state.eval_mode or facts.get("before_appointments"):
        instruction += ("\n若有 before_appointments 且涉及赶场，优先说明当天实际餐时和赶场余量。不能保证到达。"
                        "固定安排和新事项不能混同，未说具体时间的事项别自行定时。")
        if group:
            instruction += "按每段预留的依据说明来源，计划估计不能说成用户提供的时间。"
    if facts.get("user_confirmed_pickup"):
        instruction += "\nuser_confirmed_pickup 是本人已确认的单餐取餐时刻，无须再问。不要替供餐方作保证。"
    if facts.get("canteen_check_count"):
        instruction += "\n食堂供餐时间需另核实。系统会附上具体餐次的确认提醒，请勿重复或承诺到点一定有饭。"
    elif facts.get("canteen_unconfirmed"):
        instruction += "\n食堂供餐仍未核实。无需重复提醒，不声称已确认开餐或保证能打到饭。"
    if group and facts.get("paused") and not facts.get("exercise_stop"):
        instruction += ("\n区分本次已办好的事项与仍暂停的运动。分句说明哪些已生效，运动只交代暂停状态和由谁复评，"
                        "不推断恢复条件，不推荐替代训练。")
    elif state.eval_mode or facts.get("activity_unconfirmed"):
        instruction += "\n有 activity_unconfirmed 时，运动没有更新，不提供代替执行的运动建议，只交代其他已核实事项。"
    if facts.get("planning_cancelled"):
        instruction += "\n本轮规划已由用户撤销，系统会附上停止说明。正文只保留必要的安全答疑，不要提供饮食或活动安排。"
    if facts.get("purine_unverified"):
        instruction += "\n请说明嘌呤总量缺少数据，不能判断达标。不要报未经核实的含量或承诺。"
    if facts.get("exercise_stop"):
        instruction += team._MEALS_AFTER_STOP if facts.get("independent_meals") else (
            "停练原话将放在最前。不要改写、评价伤情或提出运动建议，仅交代剩余已核实事项的范围。")
    request = _group_context(state, task, scope, plan) if group else {**task, **scope}
    if facts.get("group_details"):
        instruction += ("\n逐日明细由已核验结果直接展示。group_details 中 meals 是每顿菜品与餐时，daily_costs 是逐日餐费，"
                        "activities 是实际安排。attached 项会自动附在答复后，already_shown 项已经由同事完整说过。"
                        "这些明细都已具备，不要声称看不到、缺少或用原餐单作占位。不要另列一张表或再抄菜单。"
                        "直接说本轮的结论、真正的变化和限制，日费用必须按对应日期查，不能用每日预算代替实际估价。")
    if facts.get("trial_only_rmb"):
        instruction += "\n试算 trial_only_rmb 是假设替换后的餐价和当日合计，不得当成已改动的正式餐费。"
    if request.get("用户已读的讨论"):
        instruction += ("\n用户已读的讨论只供衔接，see 指向同事依据中的原话。不要从中推断事实、数字或新授权。"
                        "不要重问专家已经问过的事，check 和 safety 由系统保留。简洁给出一起考虑后的取舍或下一步。"
                        "协调未达成的分歧时，以最终核对为准。未落实的改动不能让用户照着执行；"
                        "原安排与新条件冲突时说明受影响的部分、实际缺口和下一步。")
        if any(m.get("intent") == "coordinate" for m in request["用户已读的讨论"]):
            instruction += ("同事以 coordinate 请你协调。请直接回应卡在哪里，按用户的优先级给出取舍。"
                            "若仍缺本人决定，只问能决定下一步的那一个问题。明确哪些只是意见、哪些已经实际落实。")
        elif not any(facts.get(k) for k in ("activities", "meals", "actual_activity", "cited_schedule")):
            instruction += ("群里已经有详细回答。只补一句此前还没讲清的先后次序、判断依据或冲突时怎样选。"
                            "若专家已解决，直接点出这个决定对用户最关心的事意味着什么。"
                            "不拼接任何人的原话，不再列做法、安慰或追问。必要的新危险和漏掉的限制仍必须说。")
    messages = [{"role": "system", "content": instruction}, {"role": "user", "content": team._json(request)}]
    for _ in range(2):
        if not reserve():
            state.entry_profile.setdefault("delivery_checks", []).append("revoked_or_limit")
            return None
        try:
            with manager.activate(state.session_id):
                content = manager.call(messages, max_retries=0)
        except ModelCallError:
            state.entry_profile.setdefault("delivery_checks", []).append("model_error")
            return None
        answer, error = _validate(content, state, scope, isolated)
        if answer:
            break
        state.entry_profile.setdefault("delivery_checks", []).append(error)
        # 不将被拒绝的医疗判断、错误数字或隔离内容作为下一次请求的依据。
        messages[0]["content"] += "\n上次未通过检查。" + error
    else:
        return None
    return team.with_checked_notes(state, plan, facts, answer)
