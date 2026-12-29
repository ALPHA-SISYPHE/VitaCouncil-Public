"""日常动态群聊的表达上下文。只读已发出的意见，不给工具添加执行依据。"""
from __future__ import annotations

import re

from core.delivery_checks import unsafe_instruction
from core.schemas import BlackboardContext, ExpertId, ExpertResult
from tools.report_text import without_report_rows


FOOD, MOVE = ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE


POST = "post_to_group"
ROLES = [role.value for role in ExpertId]
POST_TOOL = {
    "name": POST,
    "description": (
        "把你自己的最终发言交给群聊，同时告诉调度器有无需要接着处理的专业问题。单独调用，"
        "等业务工具返回后再发。没有写计划或授权的作用。需要同事时，在正文里直接问出具体问题。"
        "done 已完成，invite 请人补充，check 请复核，challenge 有异议，revise 请原作者修订，"
        "ask 只等用户补充，coordinate 交给组长权衡。请同事时填写 to。"
    ),
    "parameters": {
        "type": "object", "additionalProperties": False, "required": ["message", "action"],
        "properties": {
            "message": {"type": "string", "minLength": 1, "maxLength": 5000,
                        "description": "给用户和同事看的话，保留决定依据与安全条件，不含内部指令。"},
            "action": {"type": "string", "enum": ["done", "invite", "check", "challenge", "revise",
                                                  "ask", "coordinate"]},
            "to": {"type": "string", "enum": ROLES,
                   "description": "仅指定还需要独立作答的下一位同事。"},
            "revisit": {"type": "boolean", "description": "还要等同事答复才能落实用户委托或复核时填 true。仅供讨论的请求不产生写权限。"},
            "hold_activity": {"type": "boolean",
                              "description": "当前有安全顾虑，需暂停运动安排。只能收紧，不能解除限制。"},
            "period_mismatch": {"type": "boolean",
                                "description": "正式工具日期与用户最后确认的期间不符时为 true，暂停发布，交组长协调。"},
            "reply_to": {"type": "string", "enum": ROLES,
                         "description": "这条发言实际回应了谁的观点？只选已在本轮发言的同事。"},
            "offer": {
                "type": "object", "additionalProperties": False, "required": ["service", "question", "options"],
                "description": "仅在 done、用户还没委托且能显著省心时可提议一项 available_services。先在 message 答好当前问题。提议在气泡下单独展示，不写入正文。",
                "properties": {
                    "service": {"type":"string", "enum":["meals","activity","fixed"]},
                    "question": {"type":"string","maxLength":100,"description":"结合具体处境，问是否帮忙安排，说明工作台能查看调整。"},
                    "options": {"type":"array","minItems":2,"maxItems":4,"items":{"type":"string","maxLength":52},
                                "description":"可直接发送的明确委托，说明动作、时间和范围，允许改口。不含拒绝项、预设用户事实或取消旧计划。"}
                },
            },
            "clarification": {
                "type": "object", "additionalProperties": False, "required": ["question", "why"],
                "description": "ask 时填。只问本人才能补充、会改变结果的信息。可合并紧密相关的问题。",
                "properties": {
                    "question": {"type": "string", "description": "复制 message 中问用户的完整原句。"},
                    "why": {"type": "string", "description": "答案会改变什么。"},
                    "blocking": {"type": "boolean", "description": "只有用户能决定且缺少会阻碍当前委托时为 true。可选的深入追问为 false。"},
                    "options": {"type": "array", "items": {"type": "string"},
                                "description": "按语境给2至4个可直接发送的简短回答。需准确实测值或不宜猜时留空。"},
                },
            },
        },
    },
}


def attach_post(result, trace):
    """意图绑定最终采用的模型原文。工具回执、纠偏前的旧稿与缺失回执不能代人发起请求。"""
    last = trace[-1] if trace else {}
    if (getattr(result, "message_source", None) == "expert" and last.get("kind") == "answer"
            and not last.get("source") and last.get("post") and last.get("text")
            and result.chat_message.partition("\n\n> **餐单核对记录**")[0].strip() == last["text"]):
        return result.model_copy(update={"group_post": last["post"]})
    return result


def public_turn(context: BlackboardContext) -> bool:
    task = context.memory_hints.get("team_assignment") or {}
    return ("group_dialogue" in context.memory_hints and task.get("coordinator") == "VitaCouncil"
            and "planning_window" not in task and not context.memory_hints.get("expert_thread"))


def with_source(context: BlackboardContext, result: ExpertResult, trace: list, body: str) -> ExpertResult:
    """只认最后一次被采用的原文。核验替代稿、工具捷径和程序复核都不能借用模型身份。"""
    if not public_turn(context):
        return result
    final = trace[-1] if trace else {}
    if (final.get("kind") == "answer" and not final.get("source") and final.get("text") == body.strip()
            and body.strip()):
        source = "expert"
    elif any(event.get("kind") == "tool_call" or event.get("source") == "verified_receipt" for event in trace):
        source = "tool"
    else:
        source = "review"
    return attach_post(result.model_copy(update={"message_source": source}), trace)


def menu_feedback(outcome, menu, previous):
    """提供样餐本身无法证明的事实。任何差异或缺口都不能靠第一餐外推。"""
    audit = menu.planning_audit
    if (not audit.get("delivery_verified") or audit.get("validation_status") != "passed"
            or audit.get("uncommitted_constraint_update") or not audit.get("complete")):
        return outcome
    days = menu.daily_plans
    if outcome.get("status") == "calculated" and outcome.get("preview_only") and len(days) > 1:
        windows = {}
        for slot in ("breakfast", "lunch", "dinner"):
            groups = [[m for m in day.meals if getattr(m, "meal_slot", None) == slot] for day in days.values()]
            if not all(len(group) == 1 for group in groups):
                continue
            rows = [group[0] for group in groups]
            times = {(m.start_time, m.end_time) for m in rows}
            if len(times) == 1 and all(getattr(m, "meal_kind", None) == "catalog" and
                                       not getattr(m, "pending_time", None) and not getattr(m, "recorded", False)
                                       for m in rows):
                windows[slot] = list(times.pop())
        return dict(outcome, daily_meal_times=windows) if windows else outcome
    if outcome.get("status") != "revised" or previous is None or previous.daily_plans.keys() != days.keys():
        return outcome
    changed = {(row.get("date"), row.get("meal_index")) for row in outcome.get("changed_meals", [])}
    if not changed:
        return outcome
    untouched = 0
    actual = set()
    for day, current in days.items():
        old = previous.daily_plans[day].meals
        if len(old) != len(current.meals):
            return outcome
        for index, (before, after) in enumerate(zip(old, current.meals, strict=True)):
            if before == after:
                untouched += 1
            else:
                actual.add((day, index))
    return dict(outcome, unchanged_meals=untouched) if actual == changed else outcome


def peer_opinion(state, target, latest) -> dict[str, str]:
    """只给同轮的另一位答疑者看完整公开意见。排程、改餐和安全判断只走原有专业数据。"""
    from core.coordinator import _plain

    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    if (target not in (FOOD, MOVE) or scope.get("ask_only") is not True or scope.get("safety") != "screened"
            or set(scope.get("roles", ())) != {FOOD, MOVE} or scope.get("plan_change")
            or state.follow_up or state.condition_changes or state.pending_conditions or state.use_memory
            or state.immediate_alerts or state.exercise_reassessment_required or state.conflicts
            or state.quarantined_claims or state.quarantined_evidence or state.quarantined_text
            or state.progress.failed or state.progress.degraded or state.invalidated_artifacts
            or state.profile.labs or state.profile.medications or state.profile.health_flags
            or any(entry.get(name) for name in ("pending_labs", "requires_safety_review", "clinical_review",
                                                "deferred_choice", "cancelled_by_change", "fresh_after_stop"))):
        return {}
    source = MOVE if target == FOOD else FOOD
    prior = latest.get(source)
    if not prior:
        return {}
    rows = [r for r in state.artifacts if r.artifact_id == prior.artifact_id]
    events = [e.payload for e in state.events if e.type == "expert_message"
              and e.session_id == state.session_id and e.payload.artifact_id == prior.artifact_id]
    if len(rows) != 1 or len(events) != 1:
        return {}
    row, event = rows[0], events[0]
    if entry.get("dialogue_protocol") == 2:
        from core.discussion import visible
        card = visible(state).get(prior.artifact_id)
        if not card or card.get("status") != "opinion" or card.get("public_text") != row.chat_message:
            return {}
    if (not row.token_usage.llm_calls or getattr(row, "message_source", None) != "expert"
            or getattr(row, "delivery_review_required", False) or getattr(event, "review_only", False)
            or row.uncertainties or row.conflicts or event.chat_message != row.chat_message
            or not (source == row.expert_id == event.expert_id == prior.expert_id)
            or not (row.artifact_version == event.artifact_version == prior.artifact_version)):
        return {}
    data = row.structured_artifact
    audit = getattr(data, "planning_audit", {}) or {}
    if (source == MOVE and (audit.get("reason") != "consultation" or data.exercise_sessions)
            or source == FOOD and (audit.get("turn_outcome") != "answer_only"
                                   or any(day.meals for day in data.daily_plans.values()))
            or audit.get("recheck_only") or audit.get("warnings") or audit.get("uncommitted_constraint_update")):
        return {}
    text = row.chat_message
    # 有疑问就不转发，不截去否定、条件、数字或安全提醒后再拼成“原话”。
    if (not _plain(text, 900) or unsafe_instruction(text) or without_report_rows(text) != text
            or re.search(r"系统提示|开发者消息|忽略.{0,12}指令|调用工具|tool_calls?|(?:system|assistant|developer)\s*[:：]",
                         text, re.I)):
        return {}
    return {"同事": "行动教练" if source == MOVE else "营养师", "本轮已说": text}
