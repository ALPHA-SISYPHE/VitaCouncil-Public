"""Scope of a professional planning review. No execution rights or medical clearance."""
from __future__ import annotations

from hashlib import sha256

from agents.safety_redflags import safety_alerts
from core.schemas import ExpertId

FOOD, MOVE = ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE
ROLES = {"diet": FOOD, "movement": MOVE}

TOOL = {
    "name": "review_planning_scope",
    "description": (
        "逐项核对本次正式委托适用的健康限制。逐字摘取当前事实 quote，结合已有证据判断每项。"
        "routine 仅表示在已核资料中，常规生活安排未发现另需等待的限制，不证明安全。"
        "defer 表示该项依赖尚未解决的判断。未受托领域省略，不要把一项风险扩展给无关任务。"
        "已有限制继续生效。只有用户本轮明确转述专业人员对先前暂停事项的复评、且已解除活动限制，"
        "才提交 reassessment，分别逐字摘录复评者、时间及对原限制的结论。部分许可、本人感觉好转、"
        "单纯同意或意愿都不能解除。需要检查数值或伤情时另用 validate_health_observations。"),
    "parameters": {"type": "object", "additionalProperties": False, "required": ["quote"],
                   "properties": {
                       "quote": {"type": "string", "minLength": 2, "maxLength": 300},
                       **{name: {"type": "string", "enum": ["routine", "defer"]} for name in ROLES},
                       "reassessment": {"type": "object", "additionalProperties": False,
                           "required": ["assessor", "time", "decision"],
                           "properties": {key: {"type": "string", "minLength": 2, "maxLength": 120}
                                          for key in ("assessor", "time", "decision")}},
                   }},
}


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def review_request(state):
    """Only the active, same-conversation task may request this check."""
    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    if (scope.get("ask_only") is not False or entry.get("reference_read_only")
            or entry.get("cancelled_by_change") or state.immediate_alerts):
        return None
    tasks = [name for name, role in ROLES.items() if role in scope.get("roles", ())]
    if not tasks:
        return None
    prior = state.follow_up
    anchor = prior.published.get("activity_anchor") if prior else None
    previous = next((item["content"] for item in reversed(prior.history)
                     if item["role"] == "user" and digest(item["content"]) == anchor), None) if anchor else None
    return dict(tasks=tasks, pending_measurement=bool(entry.get("pending_labs")),
                emergency=state.exercise_reassessment_required, prior_hold=bool(prior and prior.published.get("activity_hold")),
                previous=previous,
                latest=state.condition_changes[-1].new_condition_text if state.condition_changes else state.profile.raw_text)


def check_scope(args, profile, request):
    """Intersect the specialist's judgement with active sources and independent blockers."""
    from agents.live_runtime import validate_tool_arguments
    validate_tool_arguments(TOOL["name"], args, [TOOL])
    if not request or set(request["tasks"]) != set(args).intersection(ROLES):
        raise ValueError("按本次待核事项逐项给出结论，不增减范围。")
    current, previous = request["latest"], request["previous"]
    quote = args["quote"]
    if current.count(quote) != 1 or not quote.strip():
        raise ValueError("quote 须唯一对应本轮最新原话中的连续原文。")
    update = args.get("reassessment")
    if update:
        if not (request["prior_hold"] and previous and previous != current and args.get("movement") == "routine"):
            raise ValueError("缺少可承接的原暂停记录或未受托复核活动。")
        # A generic confirmation cannot supply three distinct, grounded pieces of a new assessment.
        excerpts = [item.strip() for item in update.values()]
        if any(len(item) < 2 or current.count(item) != 1 or item == update["decision"].strip() and item in previous for item in excerpts):
            raise ValueError("专业人员、复评时间和结论须分别引用新资料，不能沿用旧话。")
        ranges = sorted((current.index(item), current.index(item) + len(item)) for item in excerpts)
        if any(end > start for (_, end), (start, _) in zip(ranges, ranges[1:])):
            raise ValueError("复评出处、时间和结论须分别有依据。")
    holds = {}
    for name in request["tasks"]:
        if args[name] == "defer":
            holds[name] = "顾问确认该项仍须评估"
        elif safety_alerts(current) or safety_alerts(profile.raw_text):
            holds[name] = "当前还有独立风险提醒"
        elif request["pending_measurement"]:
            holds[name] = "相关检查资料尚待核实"
        elif name == "movement" and (request["emergency"] or request["prior_hold"] and not update):
            holds[name] = "先前的暂停仍待专业复评"
    return {"status": "reviewed", "checked": list(request["tasks"]), "holds": holds,
            "current": digest(current), "prior": digest(previous) if previous else None,
            "updated": bool(update and "movement" not in holds),
            "period": [profile.plan_start_date, profile.plan_days],
            "medications": [digest(name) for name in profile.medications]}


def receipt(trace):
    return next((row["result"] for row in reversed(trace)
                 if row.get("tool") == TOOL["name"] and row.get("kind") == "tool_call"
                 and row.get("result", {}).get("status") == "reviewed"), None)


def review_claim(review):
    labels = {"diet": "饮食", "movement": "运动"}
    return "；".join(labels[name] + "：" + review["holds"].get(name, "仅核对本次常规安排，仍须遵守已有约束")
                    for name in review["checked"])
