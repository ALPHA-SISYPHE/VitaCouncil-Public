"""Bounded access to the last published exercise plan in a group follow-up."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from agents.fitness_schedule import _clock_to_minutes, _energy_kcal, _weekday
from agents.safety_redflags import resolve_safety_alerts, safety_alerts
from core.schemas import (
    BlackboardContext, ExpertId, FitnessArtifact, HealthFlag, NutritionArtifact,
    RiskArtifact, UserHealthProfile,
)


def review_source(profile: UserHealthProfile, context: BlackboardContext) -> str:
    """澄清后首问仍在画像中。只把最新本人补充交给授权校验，不能拼接助手追问。"""
    assignment = context.memory_hints.get("team_assignment")
    if isinstance(assignment, dict) and "latest_user_change" in assignment:
        latest = assignment["latest_user_change"]
        return latest if isinstance(latest, str) else ""
    return profile.raw_text


class PublishedActivity(BaseModel):
    """Engine-only input. Never reconstruct a plan from displayed text or history."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1)
    artifact_id: str = Field(min_length=1)
    artifact_version: StrictInt = Field(ge=1)
    plan_start_date: str
    activity: FitnessArtifact
    scope: Literal["single", "partial_week", "full_week", "period", "activity_log"]
    constraints: dict[str, Any]
    availability_windows: list[dict[str, Any]] | None
    health_flags: list[HealthFlag]
    risk: RiskArtifact | None
    changed_fields: list[str]

    def commit_arguments(self) -> dict[str, Any]:
        """Rebuild inputs only. Neither energy totals nor old evidence are reused."""
        return session_inputs(self.activity, self.scope, self.constraints, self.availability_windows)

    def changed_dates(self, plan: FitnessArtifact) -> list[str]:
        def rows(artifact):
            dates = {_weekday(day): day for day in artifact.daily_totals}
            result = defaultdict(list)
            for row in artifact.exercise_sessions:
                day = row.date or dates[row.day_of_week]
                result[day].append((row.start_time, row.end_time, row.label))
            return result

        old, new = rows(self.activity), rows(plan)
        return sorted(day for day in plan.daily_totals if sorted(old[day]) != sorted(new[day]))

    def blocker(self, profile: UserHealthProfile, context: BlackboardContext) -> str | None:
        """A new or ambiguous restriction takes precedence over any reuse request."""
        if context.active_conflicts or context.quarantined_claims or context.stale_judgment_ids:
            return "当前仍有待核实的冲突或限制，暂不沿用训练。"
        if set(self.changed_fields) - {
            "fixed_schedule", "sleep_window", "weight_kg", "daily_budget_rmb", "dietary_preferences",
        }:
            return "你补充的条件可能影响运动，这次还没改排。请确认现在有哪些运动或时段需要避开。"
        current = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
        risk = current.structured_artifact if current is not None else None
        if not isinstance(risk, RiskArtifact):
            return "本轮缺少可核对的风控结果，暂不沿用训练。"
        assessment = getattr(risk, "assessment_metadata", {}) or {}
        if not isinstance(assessment, dict) or assessment.get("reason") == "red_flag":
            return "本轮有待优先处理的安全提示，请先暂停运动并按风控提示处理。"
        latest = review_source(profile, context)
        alerts = resolve_safety_alerts(safety_alerts(profile.raw_text) + list(risk.redlines)
                                       + (safety_alerts(latest) if latest != profile.raw_text else []))
        if any(text == rule["message"] for text, rule in alerts.items()):
            return "当前不适需要优先处理，请先暂停运动并按风控提示及时就医。"
        prior = self.risk or RiskArtifact()
        if (set(profile.health_flags) != set(self.health_flags)
                or set(risk.risk_flags) != set(prior.risk_flags)
                or set(risk.redlines) != set(prior.redlines)
                or set(risk.contraindicated_movements) != set(prior.contraindicated_movements)):
            return "本轮健康情况或运动禁忌有变化，请先暂停训练，确认新的运动限制。"
        flags = set(risk.risk_flags) | set(profile.health_flags)
        if (flags & {HealthFlag.ANKLE_SPRAIN, HealthFlag.SHOULDER_INJURY, HealthFlag.LUMBAR_STRAIN}
                or HealthFlag.KNEE_INJURY in flags and not self.constraints["knee_injury"]):
            return "现有动作筛选条件不足以核对伤病限制，请先暂停并确认适合的动作。"
        current = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        menu = current.structured_artifact if current is not None else None
        prior_meals = context.memory_hints["previous_published_turn"].get("meals")
        if isinstance(menu, NutritionArtifact):
            audit = getattr(menu, "planning_audit", {}) or {}
            if (set(menu.daily_plans) != set(self.activity.daily_totals)
                    or not isinstance(audit, dict) or audit.get("turn_outcome") == "rejected"
                    or audit.get("validation_status") == "needs_revision"
                    or audit.get("uncommitted_constraint_update")):
                return "本轮餐时或限制尚未核实，暂不沿用训练。"
        if prior_meals and (not isinstance(menu, NutritionArtifact) or not isinstance(prior_meals, dict)
                            or any(day not in menu.daily_plans or not menu.daily_plans[day].meals
                                   for day, meals in prior_meals.items() if meals)):
            return "缺少本轮餐时，无法核对餐后保护时段。"
        return None


def session_inputs(activity: FitnessArtifact, scope: str, constraints: dict, availability_windows) -> dict:
    dates = {_weekday(day): day for day in activity.daily_totals}
    if len(activity.daily_totals) > 7 and any(row.date is None for row in activity.exercise_sessions):
        raise ValueError("跨周动作缺少明确日期，不能按星期推断")
    constraints = dict(constraints)
    args = {
        "scope": scope,
        "knee_injury": constraints.pop("knee_injury"),
        "knee_injury_quote": constraints.pop("knee_injury_quote"),
        "constraints": constraints,
        "sessions": [
            {"date": row.date or dates[row.day_of_week], "exercise": row.label,
             "start_time": row.start_time,
             "duration_min": _clock_to_minutes(row.end_time) - _clock_to_minutes(row.start_time)}
            for row in activity.exercise_sessions
        ],
    }
    if availability_windows is not None:
        args["availability_windows"] = availability_windows
    return args


def checked_session_inputs(activity: FitnessArtifact) -> dict | None:
    """Reconstruct a tool request from the engine's own independently replayed action plan."""
    audit = getattr(activity, "planning_audit", None)
    if not isinstance(audit, dict) or audit.get("mode") != "model_tool_loop" or not activity.daily_totals:
        return None
    try:
        return session_inputs(activity, audit["scope"], audit["constraints"], audit.get("availability_windows"))
    except (KeyError, TypeError, ValueError):
        return None


def published_activity(profile: UserHealthProfile, context: BlackboardContext,
                       days: list[str]) -> PublishedActivity | None:
    previous = context.memory_hints.get("previous_published_turn")
    raw = context.memory_hints.get("follow_up_activity_basis")
    if not isinstance(previous, dict) or not isinstance(raw, dict):
        return None
    try:
        basis = PublishedActivity.model_validate(raw)
    except ValueError:
        return None
    if (basis.session_id != previous.get("session_id") or not basis.session_id.strip()
            or not basis.artifact_id.strip() or basis.plan_start_date != profile.plan_start_date
            or basis.plan_start_date != days[0] or sorted(basis.activity.daily_totals) != days
            or (not basis.activity.exercise_sessions and not getattr(basis.activity, "activity_log", None))
            or basis.activity.replaced_exercises
            or any(row.is_fixed or row.end_day_of_week for row in basis.activity.exercise_sessions)
            or set(basis.constraints) - {"transitions", "quiet", "exclude", "custom_activities"} != {"scene", "equipment", "intensity", "allowed_resources",
                                         "knee_injury", "knee_injury_quote"}
            or not isinstance(basis.constraints["knee_injury"], bool)):
        return None
    return basis


def thread_activity(profile: UserHealthProfile, context: BlackboardContext,
                    days: list[str]) -> PublishedActivity | None:
    """Only a live, same-window single-expert plan can support an in-place edit."""
    if (context.memory_hints.get("expert_thread") is not True
            or "previous_published_turn" in context.memory_hints
            or "follow_up_activity_basis" in context.memory_hints):
        return None
    latest = context.latest_artifacts.get(ExpertId.FITNESS_SCHEDULE)
    plan = latest.structured_artifact if latest else None
    audit = getattr(plan, "planning_audit", None)
    if (not isinstance(plan, FitnessArtifact) or not isinstance(audit, dict)
            or audit.get("mode") != "model_tool_loop"
            or not (plan.exercise_sessions or getattr(plan, "activity_log", None))
            or audit.get("reason") not in (None, "consultation")
            or sorted(plan.daily_totals) != days or not isinstance(audit.get("constraints"), dict)):
        return None
    try:
        return PublishedActivity(
            session_id="expert_thread", artifact_id=latest.artifact_id,
            artifact_version=latest.artifact_version, plan_start_date=days[0], activity=plan,
            scope=audit.get("scope"), constraints=audit["constraints"],
            availability_windows=audit.get("availability_windows"),
            health_flags=profile.health_flags, risk=None, changed_fields=[],
        )
    except ValueError:
        return None


def review_tool() -> dict[str, Any]:
    return {
        "name": "review_published_activity",
        "description": (
            "依据本轮完整语义判定运动范围。未要求改练、没有新的运动限制时选 retain，"
            "直接核验并保留原动作，不必抄写。用户暂停训练选 pause，安全或范围不清楚选 clarify。"
            "局部调整选 revise，dates 列获准日期。替换当天整段训练时省略 targets，"
            "只换其中几个动作时用 targets 指定原开始时间。仅明确要求全周期重排时选 replan。"
            "新不适优先调用 check_exercise_red_flags。修改餐食不代表授权修改训练。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["retain", "pause", "clarify", "revise", "replan"]},
                "quote": {"type": "string", "minLength": 1,
                          "description": "连续引用最新用户原话，保留对象、否定和限制。有 latest_user_change 时只引用该答复，勿引用首问或助手追问。"},
                "dates": {"type": "array", "items": {"type": "string", "format": "date"},
                          "maxItems": 7, "uniqueItems": True, "description": "仅 revise 填写获准改动的日期"},
                "targets": {
                    "type": "array", "minItems": 1, "maxItems": 28, "uniqueItems": True,
                    "description": "只改指定动作时必须列出这些动作原有的日期和开始时间，避免改到同日其他动作。",
                    "items": {"type": "object", "required": ["date", "start_time"],
                              "additionalProperties": False,
                              "properties": {"date": {"type": "string", "format": "date"},
                                             "start_time": {"type": "string"}}},
                },
                "show_dates": {"type": "array", "items": {"type": "string", "format": "date"},
                               "maxItems": 7, "uniqueItems": True,
                               "description": "用户询问现有日程时，列出想看的日期。只展示，不授权修改。"},
            },
            "required": ["action", "quote"],
            "additionalProperties": False,
        },
    }


@dataclass
class ActivityReview:
    """The model interprets the request. Only the commit tool may produce a plan."""

    basis: PublishedActivity
    blocked: str | None
    action: str | None = None
    dates: tuple[str, ...] = ()
    targets: tuple[tuple[str, str], ...] = ()
    show_dates: tuple[str, ...] = ()
    failure: str | None = None
    blocked_times: tuple[str, ...] = ()

    def declare(self, args: dict, source: str, commit: Callable[[dict], dict]) -> dict:
        action, quote, dates = args.get("action"), args.get("quote"), args.get("dates", [])
        if self.blocked:
            return {"status": "blocked", "reason": self.blocked}
        if not isinstance(quote, str) or not quote.strip() or quote not in source:
            self.failure = "没能从你最新的留言核实调整范围，本轮未改排。请确认想改哪天的哪些运动。"
            return {"status": "tool_error", "detail_codes": ["arguments_source"],
                    "error": "请连续引用用户最新一条原话。有 latest_user_change 时只能从中取原文，不能引用首问、助手追问或历史答复。"}
        if action in ("pause", "clarify"):
            self.action = action
            self.blocked = (
                "已暂停本轮训练安排，未沿用上一轮动作。" if action == "pause"
                else "是否要调整训练或当前能否运动还不明确，请先确认。原训练暂未沿用。"
            )
            return {"status": "blocked", "reason": self.blocked}
        if self.action is not None:
            if self.action == "revise":
                return {"status": "tool_error", "error": "已确认修改范围，不能重复声明。请直接用 commit_fitness_plan 的 scoped 提交替换项。",
                        "dates": list(self.dates)}
            return {"status": "tool_error", "error": "已确认本轮范围，不能重复声明或扩大修改范围。"}
        if (action not in ("retain", "revise", "replan") or not isinstance(dates, list)
                or bool(dates) != (action == "revise")
                or any(day not in self.basis.activity.daily_totals for day in dates)):
            return {"status": "tool_error", "error": "请仅为 revise 列出明确获准改动的周期内日期。"}
        targets = tuple((row["date"], row["start_time"]) for row in args.get("targets", []))
        known = {(row["date"], row["start_time"]) for row in self.basis.commit_arguments()["sessions"]}
        if targets and (set(dates) != {day for day, _ in targets} or not set(targets) <= known):
            return {"status": "tool_error", "error": "指定动作须来自获准日期内的原有训练时段。"}
        show = args.get("show_dates", [])
        if any(day not in self.basis.activity.daily_totals for day in show):
            return {"status": "tool_error", "error": "只能查看当前计划内的日期。"}
        self.action, self.dates, self.targets, self.show_dates = action, tuple(dates), targets, tuple(show)
        self.failure = None
        if action == "retain":
            return self.recheck(commit)
        if action == "revise":
            selected = [row for row in self.basis.commit_arguments()["sessions"]
                        if row["date"] in self.dates and (
                            not self.targets or (row["date"], row["start_time"]) in self.targets)]
            return {"status": "ready", "action": action, "dates": dates,
                    "previous_sessions": selected,
                    "note": ("尚未提交。用 commit_fitness_plan 只传 scope=scoped 和 sessions。"
                             "每项按原动作格式给 date、start_time、exercise、duration_min。"
                             + ("仅替换指定动作，同日其余动作自动保留。" if self.targets else
                                "列出获准日期改后的全部动作，可用一项替换多项。其他日期自动保留。"))}
        return {"status": "ready", "action": action, "dates": dates,
                "note": "尚未提交。请按本轮授权核对动作和可用时段后提交整个周期。"}

    def recheck(self, commit: Callable[[dict], dict]) -> dict:
        if self.blocked:
            return {"status": "blocked", "reason": self.blocked}
        self.action = "retain"
        args = self.basis.commit_arguments()
        result = commit(args)
        # A new calendar event grants no permission to move a published workout.
        # Keep every unaffected session, after a fresh commit and engine replay.
        issues = result.get("issues", ())
        if ("fixed_schedule" in self.basis.changed_fields and issues
                and len(issues) == result.get("issue_count")
                and set(result.get("detail_codes", ())) == {"slot_fixed"}):
            blocked = {issue["index"] for issue in issues}
            self.blocked_times = tuple(f"{r['date']} {r['start_time']}" for i, r in enumerate(args["sessions"])
                                       if i in blocked)
            rest = [r for i, r in enumerate(args["sessions"]) if i not in blocked]
            if rest:
                result = commit({**args, "sessions": rest, "scope": "partial_week"})
                if result.get("committed"):
                    return {"status": "partial", "committed": True, "count": len(rest),
                            "deferred": list(self.blocked_times),
                            "note": "与固定日程重叠的动作暂缓，其他动作已复核。请用户补充可运动时段。"}
                self.blocked_times = ()
            else:
                self.blocked = "现有训练都与新日程重叠，本轮暂缓。请补充其他可以运动的时段。"
                return {"status": "blocked", "reason": self.blocked}
        if not result.get("committed"):
            self.blocked = conflict_receipt(result)
            return {"status": "blocked", "reason": self.blocked}
        return {"status": "unchanged", "committed": True, "count": len(result["sessions"]),
                "note": "已按本轮条件复核，动作和时间未变，无需再提交。"}

    def submit(self, args: dict, commit: Callable[[dict], dict]) -> dict:
        if self.blocked:
            return {"status": "blocked", "reason": self.blocked}
        if self.action not in ("revise", "replan"):
            return {"status": "tool_error", "error": "改动训练前先用 review_published_activity 确认本轮授权。"}
        previous = self.basis.commit_arguments()
        scoped = args.get("scope") == "scoped"
        if scoped:
            if (self.action != "revise" or not isinstance(args.get("sessions"), list)
                    or set(args) - {"scope", "sessions", "knee_injury", "constraints", "availability_windows"}):
                self.failure = "局部调整只接受 revise 授权范围内的 sessions，不允许轮换或修改运动条件。"
                return {"status": "tool_error", "error": self.failure}
            updates = args["sessions"]
            if any("duration_min" not in row for row in updates):
                self.failure = "还没核实新动作的时长，本轮未改排。"
                return {"status": "tool_error", "detail_codes": ["arguments_duration"],
                        "error": "局部替换须明确每项 duration_min，勿用动作库默认时长代替用户指定时长。"}
            if any(row.get("date") not in self.dates for row in updates):
                self.failure = "提交内容改动了指定日期以外的训练，本轮未通过范围核对。"
                return {"status": "tool_error", "error": self.failure}
            if self.targets and any(
                sum(row["date"] == day for row in updates)
                > sum(target_day == day for target_day, _ in self.targets)
                for day in self.dates
            ):
                self.failure = "提交内容超出了指定动作的范围，不能增加额外训练。"
                return {"status": "tool_error", "error": self.failure}
            kept = [row for row in previous["sessions"] if row["date"] not in self.dates
                    or self.targets and (row["date"], row["start_time"]) not in self.targets]
            # Keep the original order within every untouched day, including older plans
            # submitted in a non-chronological order.
            merged = sorted(kept + updates, key=lambda row: (
                row["date"], row["start_time"] if row["date"] in self.dates else ""))
            args = {**previous, **args, "sessions": merged, "scope": previous["scope"]}
        if args.get("knee_injury") != previous["knee_injury"]:
            self.blocked = "本轮膝部保护条件有变化，请先确认当前能否运动。"
            return {"status": "blocked", "reason": self.blocked}
        if previous.get("availability_windows") and not args.get("availability_windows"):
            args = {**args, "availability_windows": previous["availability_windows"]}
        if self.action == "revise":
            # The permitted dates may change. Preserve the old constraints and all
            # other days, including the duration of each individual exercise.
            if ("rotation" in args or "rest_dates" in args or not isinstance(args.get("sessions"), list)
                    or not isinstance(args.get("constraints"), dict)):
                self.failure = "请按获准范围提交具体动作，局部调整不能重排整个周期。"
                return {"status": "tool_error", "error": self.failure}

            def outside(rows):
                return sorted((row["date"], row["start_time"], row["exercise"], row.get("duration_min"))
                              for row in rows if row["date"] not in self.dates)

            if outside(args["sessions"]) != outside(previous["sessions"]):
                self.failure = "提交内容改动了指定日期以外的训练，本轮未通过范围核对。"
                return {"status": "tool_error", "error": self.failure}
            if self.targets:
                protected = [row for row in previous["sessions"]
                             if (row["date"], row["start_time"]) not in self.targets]
                submitted = {(row["date"], row["start_time"], row["exercise"], row.get("duration_min"))
                             for row in args["sessions"]}
                if (any((row["date"], row["start_time"], row["exercise"], row["duration_min"]) not in submitted
                        for row in protected) or len(args["sessions"]) > len(previous["sessions"])):
                    self.failure = "提交内容超出了指定动作的范围，其他训练不能一起改动。"
                    return {"status": "tool_error", "error": self.failure}
            resources = dict(args["constraints"])
            resources.setdefault("allowed_resources", [
                {"scene": resources["scene"], "equipment": resources["equipment"]}])
            if (resources != previous["constraints"]
                    or args.get("availability_windows") != previous.get("availability_windows")):
                self.failure = "指定日期的调整不能同时改动原有运动条件或可用时段，请先确认限制。"
                return {"status": "tool_error", "error": self.failure}
            args = {**args, "scope": previous["scope"]}
        elif args.get("scope") != ("full_week" if len(self.basis.activity.daily_totals) == 7 else "period"):
            self.failure = "本轮要求全周期调整，请核对完整计划后再提交。"
            return {"status": "tool_error", "error": self.failure}
        result = commit(args)
        self.failure = None if result.get("committed") else conflict_receipt(result)
        if scoped and result.get("issues"):
            # 核验器看到的是合并后的计划，模型只提交了替换项。把下标还原到本轮请求。
            positions = {id(row): i for i, row in enumerate(updates)}
            for issue in result["issues"]:
                row = args["sessions"][issue.pop("index")]
                if id(row) in positions:
                    issue["index"] = positions[id(row)]
                else:
                    issue["protected"] = True
            result["correction"] = (
                "按 issues 的日期、时间和原因核对本轮替换项。只重交 scope=scoped 和获准的 sessions。"
                "protected 项不在授权内，不能移动。无解时请说明冲突，不要重试原请求。"
            )
        return result


def conflict_receipt(result: dict) -> str:
    """Use only the concrete issue reported by deterministic validation."""
    if result.get("completed_session"):
        return result["error"]
    issues = result.get("issues") or []
    if issues and issues[0].get("reasons"):
        issue = issues[0]
        when = " ".join(str(issue[key]) for key in ("date", "start_time") if issue.get(key))
        return f"{when} 的训练未通过核对（{issue['reasons'][0]}）。请确认可用时段或动作，本轮未改排。"
    return "训练条件未通过复核，本轮没有提交安排。请先确认当前运动限制。"


def _energy_change(basis: PublishedActivity, plan: FitnessArtifact, day: str, weight: float) -> str:
    """只比较同体重口径的两版明细，不拿更换了体重或未知热量的旧值计算差额。"""
    if "weight_kg" in basis.changed_fields:
        return ""
    old = basis.activity.daily_totals[day].estimated_exercise_kcal_per_day
    new = plan.daily_totals[day].estimated_exercise_kcal_per_day
    if old is None or new is None or not (difference := round(new - old, 1)):
        return ""
    for session in basis.activity.exercise_sessions:
        if session.date != day and (session.date or session.day_of_week != _weekday(day)):
            continue
        met = (getattr(session, "guide", None) or {}).get("met")
        duration = _clock_to_minutes(session.end_time) - _clock_to_minutes(session.start_time)
        if not met or session.exercise_kcal != _energy_kcal(met, weight, duration):
            return ""
    return (f"当天额外消耗预计从 {old:g} 调整为 {new:g} 千卡，"
            f"{'增加' if difference > 0 else '减少'}约 {abs(difference):g} 千卡。")


def receipt(plan: FitnessArtifact, profile: UserHealthProfile, context: BlackboardContext,
            show_dates: tuple[str, ...] = ()) -> str:
    count = len(plan.exercise_sessions)
    audit = plan.planning_audit
    changed = audit.get("changed_dates", [])
    if audit.get("turn_outcome") == "retained":
        text = f"已按本轮条件复核，原有 {count} 个训练动作和时间均保留。"
    elif changed:
        label = "、".join(changed) if len(changed) <= 7 else f"{changed[0]} 至 {changed[-1]} 中 {len(changed)} 天"
        text = f"已复核并调整{label}的训练，本轮共 {count} 个动作。"
    else:
        text = f"已核对并提交 {count} 个训练动作。"
    nutrition = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    menu = nutrition.structured_artifact if nutrition is not None else None
    if not isinstance(menu, NutritionArtifact) or not any(day.meals for day in menu.daily_plans.values()):
        text += "缺少餐时，未核对餐后间隔。"
    if not profile.sleep_window:
        text += "缺少睡眠时段，未核对睡前间隔。"
    if profile.weight_kg is None:
        text += "缺少体重，未估算运动消耗。"
    basis = None
    if 0 < len(changed) <= 2 and profile.weight_kg is not None:
        days = sorted(plan.daily_totals)
        basis = published_activity(profile, context, days) or thread_activity(profile, context, days)
    for day in sorted(show_dates or (changed if len(changed) <= 2 else [])):
        rows = sorted(f"{row.start_time}–{row.end_time} {row.label}" for row in plan.exercise_sessions
                      if row.date == day or (row.date is None and row.day_of_week == _weekday(day)))
        text += "\n" + day + "  " + ("，".join(rows) if rows else "没有安排训练。")
        if basis and day in changed and (delta := _energy_change(basis, plan, day, profile.weight_kg)):
            text += "\n" + delta
    return text
