"""Dynamic policy. The controlled first pass and fixed rotation live in Engine."""
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby

from core.isolation import isolation_status, retain_for_context
from core.schemas import ConflictSignal, DispatchAction as Action, ExpertId

RISK = ExpertId.RISK_AUDITOR
FOOD = ExpertId.NUTRITIONIST
MOVE = ExpertId.FITNESS_SCHEDULE
LABEL = {RISK: "风险与就医核对", FOOD: "饮食和费用", MOVE: "运动和作息"}


@dataclass
class Decision:
    action: Action
    reason: str
    target: ExpertId | None = None
    conflicts: list[str] = field(default_factory=list)
    stale_ids: list[str] = field(default_factory=list)
    quarantine: ConflictSignal | None = None
    requests: list[dict] = field(default_factory=list)
    responding_to: list[str] = field(default_factory=list)
    request_kind: str | None = None
    consult_only: bool = False
    purpose: str | None = None
    planning_hold: str | None = None
    opinion_on: str | None = None


def _unchanged_revisions(state, current, pending):
    """用真实版本链识别无进展。同一条件下已原样退回的任务不再挤占别的修订。"""
    if not state.entry_profile.get("coordinator"):
        return set()  # 旧接口沿用原修订上限。
    stalled = set()
    by_id = {a.artifact_id: a for a in state.artifacts}
    for role, now in current.items():
        if role in state.replans:
            continue
        # 同一人连续处理几项不同冲突而成果全未变时，不能只记得最后一项。
        for step in reversed(state.dispatch_logs):
            if step.target_expert != role:
                continue
            prior = by_id.get(now.revised_from)
            if not prior or step.action != Action.REVISE_ARTIFACT or step.result_artifact_id != now.artifact_id:
                break
            before, after = prior.structured_artifact, now.structured_artifact
            # 已定位的撞餐只看实际逐餐数据。工具错误回执变了，不代表餐位变了。
            if before == after:
                stalled.update(step.triggered_by_conflicts)
            elif role == FOOD and before.daily_plans == after.daily_plans:
                stalled.update(cid for cid in step.triggered_by_conflicts if cid in state.meal_collisions)
            else:
                break
            now = prior
    return stalled.intersection(c.conflict_id for c in pending)


def dynamic_step(state, required, pending, limits, target_for, related, stale, verified):
    """Rebuild the frontier on every graph visit, including before all roles spoke."""
    run = state.progress
    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    from core.group_reply import cited_menu, preferred_role
    primary = preferred_role(state)
    required = set(required)
    latest = {a.expert_id: a for a in state.artifacts}
    current = {role: a for role, a in latest.items() if a.artifact_id not in state.invalidated_artifacts}
    if state.quarantined_claims:
        # 与实际专家黑板同口径。被隔离的版本不能满足下游前置条件。
        isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
        current = {role: a for role, a in current.items() if retain_for_context(a, isolated) is not None}

    def supported(role):
        return (role in current and role not in run.degraded | run.failed
                and verified(state, state.artifact_support.get(current[role].artifact_id, ())))

    # 模型口头放行不能推翻结构化检查，也不能覆盖本轮较早插话留下的安全前提。
    clinical = bool(state.profile.labs or state.profile.medications or state.profile.health_flags)
    from core.risk_review import needs_safety_review, planning_holds
    hard_risk = needs_safety_review(state)
    holds = planning_holds(state, current.get(RISK), supported=supported(RISK))
    if hard_risk and required:
        required.add(RISK)
    if MOVE in required and scope.get("coupled"):
        required.add(FOOD)
    missing = required - run.first_attempted
    cap = min(limits.max_revisions, limits.max_rounds - 1)
    left = limits.max_expert_calls - run.calls

    def allowed(role):
        return (role not in run.first_attempted or run.revisions.get(role, 0) < cap) and (
            role not in run.failed or role in run.retry_pending)

    from core import discussion
    proposals = discussion.proposals(state, required, allowed, left)
    requests = [p for p in proposals if not p.get("disposition")]

    def choose(role, why, action=Action.INVOKE_EXPERT, ids=None, *, extra=False):
        refs = [f"{LABEL[k]} v{a.artifact_version}" for k, a in current.items() if k != role]
        context = "；黑板已有" + "、".join(refs) if refs else ""
        decision = Decision(action, f"{why}{context}；剩余调用 {left}", role, ids or [],
                            stale_ids=stale(state, role))
        # 只有独立核准的依赖/冲突才能重算。邀请回复不替换正在使用的成果。
        if extra and role in current and (state.artifact_support.get(current[role].artifact_id)
                                          or current[role].judgments or current[role].evidences):
            decision.opinion_on = current[role].artifact_id
        decision = discussion.route(decision, proposals, extra=extra)
        if role in holds and discussion.enabled(state) and not scope.get("ask_only"):
            decision.consult_only = True
            decision.planning_hold = "safety"
            decision.purpose = holds[role] + "，先提供不依赖该结论的帮助，不提交安排"
            decision.reason += "；" + decision.purpose
        return decision

    def pause_planning(reason, dependency):
        # 业务前提未满足时不消费写权限。让已公开的请求或用户明确交给主答的问题得到回应。
        if (discussion.enabled(state) and not entry.get("unclear_change") and not state.pending_conditions
                and not state.exercise_reassessment_required and not state.immediate_alerts):
            candidates = [ExpertId(p["to"]) for p in requests]
            # 入口保存的是角色名，执行器接收 ExpertId。只接续用户实际委托的部分。
            if RISK in current or dependency != "safety":
                # 仅为配合上游产物而安排的后台复核不产生独立咨询。
                direct = {primary, *entry.get("addressed", ()), *(scope.get("tasks") or {})}
                candidates.extend(sorted((ExpertId(r) for r in missing & direct
                                          if r in scope.get("roles", ()) and r != RISK),
                                         key=lambda r: (r != primary, r.value)))
            for role in candidates:
                if not allowed(role) or role in run.failed | run.degraded:
                    continue
                if role in latest and role in state.replans and not any(p["to"] == role for p in requests):
                    continue
                decision = choose(role, reason + "，仅回应独立问题", extra=True)
                decision.consult_only = True
                decision.planning_hold = dependency
                decision.purpose = "回应具体问题，说明当前能做的部分及限制，不提交或沿用安排"
                return decision
        return Decision(Action.SYNTHESIZE_AND_STOP, reason)

    def replan_action(role):
        # Initial follow-up constraints precede this session's first version.
        return Action.INCREMENTAL_REPLAN if role in run.first_attempted else Action.INVOKE_EXPERT

    attempts = Counter((s.target_expert, cid) for s in state.dispatch_logs if s.target_expert
                       for cid in s.triggered_by_conflicts)
    stalled = _unchanged_revisions(state, current, pending) if pending else set()
    # 保持引擎的严重程度顺序，只在同一级内优先处理尚未核对的问题。
    ready = [c for _, group in groupby(pending, key=lambda item: item.severity)
             for c in sorted(group, key=lambda item: attempts[target_for(item), item.conflict_id])
             if c.conflict_id not in stalled]
    urgent = [c.conflict_id for c in pending if c.severity == "HIGH" and target_for(c) == RISK]
    # 同一条缺失检验只发给风控一次。已有重算或首次调用时合并传递，不另开一轮。
    gaps = [c.conflict_id for c in state.conflicts.values()
            if c.code == "MISSING_CRITICAL_LAB" and c.status != "RESOLVED" and c.raised_by != RISK
            and (not attempts[RISK, c.conflict_id] or RISK in run.retry_pending)]
    if allowed(RISK):
        checks = gaps + [cid for cid in urgent if cid not in stalled]
        if RISK in run.retry_pending:
            return choose(RISK, "风险核对超时，在原预算内重试", ids=checks)
        if RISK in state.replans:
            return choose(RISK, "用户条件已更新，先重核安全依据", replan_action(RISK), checks)
        if RISK in missing:
            why = ("安全前提需要核实" if hard_risk or clinical
                   else "沿用原运动安排前，先核对安全条件" if (
                       entry.get("coordinator") and not state.eval_mode and MOVE in required
                       and state.follow_up and state.follow_up.activity_basis and RISK not in scope.get("roles", ()))
                   else "按本次请求核对风险" if scope else "任务范围未确定或已有风险依赖，先核对安全前提")
            return choose(RISK, why, ids=checks)
        if checks:
            if urgent:
                return choose(RISK, "优先处理高风险分歧，再决定依赖任务", Action.REVISE_ARTIFACT, checks)
            return choose(RISK, "专家报告关键检验依据缺失，核实适用范围与待补资料", ids=checks)
    if entry.get("cancelled_by_change"):
        return Decision(Action.SYNTHESIZE_AND_STOP, "用户已撤销规划，本轮只保留必要的风险核对")
    if discussion.enabled(state) and entry.get("calendar_hold"):
        return pause_planning("排期依据不一致，撤下有关候选，待核实新日期", "calendar")
    if urgent and entry.get("coordinator"):
        return Decision(Action.SYNTHESIZE_AND_STOP, "高风险分歧未核实，暂停依赖该结论的规划", conflicts=urgent)
    independent = (discussion.enabled(state) and scope.get("ask_only") is True
                   and not (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis))
                   and not scope.get("plan_change") and not state.exercise_reassessment_required
                   and RISK in current and RISK not in run.failed | run.degraded
                   and not state.quarantined_evidence and not state.quarantined_text)
    if hard_risk and (required - {RISK} or state.replans) and not supported(RISK) and not independent:
        return pause_planning("安全前提缺少有效风控依据，暂停依赖该结论的规划", "safety")
    if (discussion.enabled(state) and entry.get("pending_fields") and not state.condition_changes
            and not scope.get("ask_only")):
        return pause_planning("计划条件仍待核实，先回应不依赖这些条件的部分", "conditions")
    if entry.get("coordinator") and entry.get("unclear_change"):
        # 连续插话时第一条可能已经排入重算队列，第二条尚不明确，旧队列不能代替新授权。
        return Decision(Action.SYNTHESIZE_AND_STOP, "最新修改范围待确认，暂缓原先排队的任务",
                        conflicts=[c.conflict_id for c in pending])

    # 排队重试或重算不代表还能执行。显式依赖必须等到上游产物通过核验。
    # 旧行动版本即使已过期，也能证明它读取过餐单。只用依赖关系排序，不复用旧内容。
    prior_action = latest.get(MOVE)
    read_menu = prior_action is not None and any(
        dep in ("nutritionist", "nutritionist.daily_plans") or dep.startswith("nutritionist.daily_plans.")
        for node in prior_action.judgments for dep in node.depends_on_constraints
    )
    # 续轮发布过的训练会按当轮餐位重新核验，即使这次只改运动且没有固定日程，
    # 也必须先取得本轮复核后的餐时。不能把跨轮的依赖误判成两项独立咨询。
    prior_menu = (state.follow_up and state.follow_up.activity_basis and
                  state.follow_up.meal_basis and state.follow_up.published.get("meals"))
    # 改期已使旧版的餐位和活动失效。两项都要重排时，先取新餐位给教练真实核对，
    # 不靠旧表推断时刻，不因用户先点名教练而先发一份还得再重算的日程。
    shifted_together = (discussion.enabled(state) and entry.get("revised_period")
                        and scope.get("ask_only") is False and {FOOD, MOVE} <= set(scope.get("roles", ())))
    needs_menu = shifted_together or scope.get("coupled") or (entry.get("coordinator") and (
        bool(prior_menu) or cited_menu(state) or read_menu and MOVE in state.replans))
    coupled = FOOD in required and MOVE in required and (
        needs_menu or "coupled" not in scope or bool(state.profile.fixed_schedule))
    # 联合答疑不提交计划。不能为了让教练参与只读讨论，强迫营养师先造一版餐单。
    advice = (entry.get("interactive") and entry.get("coordinator") and scope.get("ask_only") is True
              and not (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis)))
    menu_pending = allowed(FOOD) and (FOOD in missing or FOOD in run.retry_pending or FOOD in state.replans)
    if coupled and needs_menu and not menu_pending and not supported(FOOD):
        if (not advice or FOOD not in current or FOOD in run.failed | run.degraded
                or any(d.meals for d in current[FOOD].structured_artifact.daily_plans.values())):
            return pause_planning("缺少可核验的餐时依据，暂缓依赖餐单的排程", "meals")

    candidates = [r for r in state.replans if r not in holds and allowed(r)
                  and not (r == MOVE and coupled and menu_pending)]
    if candidates:
        role = min(candidates, key=lambda r: (r != primary, run.revisions.get(r, 0), r.value))
        prior = latest.get(role)
        why = ("条件变更 #" + ",".join(str(i + 1) for i in state.replans[role])
               if state.replans[role] else "上游版本变化或原候选已失效")
        if prior:
            why += f"，重算{LABEL[role]} v{prior.artifact_version}"
        if role == FOOD and read_menu and MOVE in state.replans:
            why += "，行动判断依赖餐时，先更新餐单"
        return choose(role, why, replan_action(role), related(state, role, ready))

    reserve = False
    for index, conflict in enumerate(ready):
        role = target_for(conflict)
        if (entry.get("coordinator") and not state.eval_mode and role not in required and role != RISK
                and entry.get("last_change", {}).get("disposition") in ("replace", "consult")):
            continue  # 保留旧分歧供回看，不能拿它替用户重新授权已撤销的任务。
        if role is None or role in holds or not allowed(role) or (role == MOVE and coupled and menu_pending):
            continue
        count = attempts[role, conflict.conflict_id]
        if (missing and conflict.severity != "HIGH" and role not in missing
                and not (role == FOOD and MOVE in missing and coupled)):
            reserve = left <= len(missing)
            if reserve or count:
                continue
        ref = conflict.target_artifact_id or conflict.raised_by
        if role in current and ref != current[role].artifact_id:
            ref = f"原始 {ref} 与当前 v{current[role].artifact_version}"
        reason = f"{conflict.raised_by} 报告 {conflict.code}，核对 {ref}，定向修订{LABEL[role]}"
        if count:
            reason += f"；此前 {count} 次未消除冲突"
        # 上文可能跳过了同一位专家的另一条冲突。交给工具的 ID 必须从本次选中的冲突开始。
        selected = [conflict, *ready[:index], *ready[index + 1:]]
        return choose(role, reason, Action.REVISE_ARTIFACT, related(state, role, selected))

    for role in sorted(run.retry_pending, key=lambda r: r.value):
        if allowed(role) and not (role == MOVE and coupled and menu_pending):
            return choose(role, "本次调用超时，剩余预算允许重试")

    for request in requests:
        target = ExpertId(request["to"])
        if target == MOVE and coupled and menu_pending:
            continue
        if target in missing:
            return choose(target, "合并本轮分工与同事的请求，核对" + LABEL[target])
        if left <= len(missing) or (missing and target != RISK):
            continue
        if target in state.replans or (hard_risk and not supported(RISK) and not independent):
            continue
        if target in required and discussion.resume_author(state, target, current.get(target), requests):
            return choose(target, "同事已回应，按本轮原委托完成复核和必要的提交")
        return choose(target, "就新反馈再判断" + LABEL[target] if target in latest
                      else "补充本轮分工以外的" + LABEL[target], extra=True)

    if missing:
        if coupled and FOOD in missing:
            return choose(FOOD, "先了解饮食建议，供后续讨论" if advice else "餐时是后续排程的输入，先取得饮食方案")
        if (discussion.enabled(state) and not primary and {FOOD, MOVE} <= missing
                and scope.get("ask_only") is False):
            return choose(FOOD, "联合规划没有指定先后，先让日程核验能读取真实餐位")
        role = min(missing, key=lambda r: (r != primary, r.value))
        why = "优先回应用户指定的主任务" if role == primary else "尚需核对"
        if coupled and role == MOVE and FOOD in current:
            why = ("只就饮食衔接讨论" if advice else f"读取营养 v{current[FOOD].artifact_version} 核对餐时与")
        if reserve:
            why = "保留未解分歧，为尚未覆盖的需求留出调用；" + why
        return choose(role, why + LABEL[role])
    if stalled:
        return Decision(Action.SYNTHESIZE_AND_STOP, "定向修订后成果未变化，保留未解分歧，等待新条件",
                        conflicts=[c.conflict_id for c in pending])
    return None
