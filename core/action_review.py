"""Replay C's deterministic commit against the engine's own pre-invocation inputs."""
from copy import deepcopy
from dataclasses import InitVar, dataclass, field
from datetime import date

from core.schemas import BlackboardContext, ExpertResult, FitnessArtifact, LatestArtifact, UserHealthProfile


def _action_inputs(context):
    """只绑定实际影响排程、授权、伤情和实绩复算的输入。界面说明和生成进度可独立改变。"""
    hints = context.memory_hints if context else {}
    prior = hints.get("previous_published_turn")
    notes = hints.get("personal_context")
    history = hints.get("conversation_history")
    assignment = hints.get("team_assignment")
    return {
        "latest_user_change": assignment.get("latest_user_change") if isinstance(assignment, dict) else None,
        "advice_only": bool(isinstance(assignment, dict) and assignment.get("coordinator") == "VitaCouncil"
                            and assignment.get("ask_only") is True),
        "interactive": bool(hints.get("team_assignment") or hints.get("interactive_schedule")
                            or hints.get("expert_thread")),
        "expert_thread": hints.get("expert_thread") is True,
        "calendar_today": hints.get("calendar_today"),
        "previous": {k: prior.get(k) for k in ("session_id", "exercise_reassessment_required", "activity", "meals")}
                    if isinstance(prior, dict) else None,
        "activity_basis": hints.get("follow_up_activity_basis"),
        "meal_time_recheck": hints.get("meal_time_recheck"),
        "blocked": bool(context and (context.active_conflicts or context.quarantined_claims
                                     or context.stale_judgment_ids)),
        "injuries": [(r.get("state"), r.get("quote")) for r in (notes if isinstance(notes, list) else [])
                     if isinstance(r, dict) and r.get("kind") == "injury" and r.get("subject") == "self"
                     and r.get("state") in ("active", "review", "today")],
        "user_sources": [r.get("content") for r in (history if isinstance(history, list) else [])
                         if isinstance(r, dict) and r.get("role") == "user"],
    }


@dataclass(frozen=True)
class ActionReplay:
    """Bind a successful pre-canonical replay to its canonical result and inputs."""

    profile: UserHealthProfile
    upstream: dict[str, LatestArtifact]
    result: ExpertResult
    support: tuple[str, ...]
    context: InitVar[BlackboardContext | None] = None
    inputs: dict = field(init=False, repr=False)

    def __post_init__(self, context):
        object.__setattr__(self, "inputs", deepcopy(_action_inputs(context)))

    def matches(self, profile, context, result, support) -> bool:
        return (context is not None and self.profile == profile and self.upstream == context.latest_artifacts
                and self.inputs == _action_inputs(context)
                and self.result == result and self.support == support)


def publish_activity_details(checked: FitnessArtifact, public: FitnessArtifact) -> None:
    """仅在引擎回放通过后调用。不给终版带入用户引文、工具入参、追踪日志或任意扩展。"""
    def select(row, fields):
        return {key: value for key, value in row.items() if key in fields}

    guide_fields = {"place", "equipment", "effort", "fallback", "cue", "before_min", "after_min",
                    "source_url", "source_code", "met", "assumption"}
    log_fields = {"id", "date", "label", "active_min", "elapsed_min", "met", "intensity", "net_kcal",
                  "gross_kcal", "source_url", "source_code", "assumption", "replaces_start_time",
                  "reference", "weight_kg", "active_estimated", "baseline_included"}
    for original, item in zip(checked.exercise_sessions, public.exercise_sessions, strict=True):
        if isinstance(guide := getattr(original, "guide", None), dict):
            item.guide = select(guide, guide_fields)
    entries = getattr(checked, "activity_log", None)
    if isinstance(entries, list) and entries:
        public.activity_log = [select(entry, log_fields) for entry in entries if isinstance(entry, dict)]
        if isinstance(getattr(checked, "actual_totals", None), dict):
            public.actual_totals = dict(checked.actual_totals)


def _minutes(value: str) -> int:
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def verify_action(profile: UserHealthProfile, context: BlackboardContext, result: ExpertResult,
                  support: tuple[str, ...]) -> bool:
    plan = result.structured_artifact
    audit = getattr(plan, "planning_audit", None)
    if (isinstance(plan, FitnessArtifact) and isinstance(audit, dict) and audit.get("reason") == "red_flag"):
        from core.red_flag_review import check_red_flag
        return check_red_flag(profile, context, result, support)
    if (not isinstance(plan, FitnessArtifact) or not isinstance(audit, dict)
            or audit.get("mode") != "model_tool_loop"
            or not (plan.exercise_sessions or getattr(plan, "activity_log", None))):
        return False
    try:
        from agents.live_fitness import execute_tool

        names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        if len(plan.daily_totals) > 7 and any(item.date is None for item in plan.exercise_sessions):
            return False
        dates = {names[date.fromisoformat(day).weekday()]: day for day in plan.daily_totals}
        constraints = dict(audit["constraints"])
        args = {
            "scope": audit["scope"],
            "knee_injury": constraints.pop("knee_injury"),
            "knee_injury_quote": constraints.pop("knee_injury_quote"),
            "constraints": constraints,
            "sessions": [
                {"date": item.date or dates[item.day_of_week], "exercise": item.label,
                 "start_time": item.start_time,
                 "duration_min": _minutes(item.end_time) - _minutes(item.start_time)}
                for item in plan.exercise_sessions
            ],
        }
        if "availability_windows" in audit:
            windows = audit["availability_windows"]
            if not isinstance(windows, list):
                return False
            # 同一提交工具重新检查窗口字段、日期或星期、数量、半小时粒度以及每次动作。
            args["availability_windows"] = windows
        replay = {}
        if "activity_change" in audit:
            response = execute_tool("estimate_activity", audit["activity_change"], profile, context, state=replay)
        else:
            response = execute_tool("commit_fitness_plan", args, profile, context, state=replay)
        if response.get("committed") is not True or replay.get("artifact") != plan:
            return False
        meta = replay["metadata"]
        # Compare before canonical ID remapping. Agent references only attest to
        # which version was read, never to the truth of an upstream medical claim.
        expected = tuple(e.evidence_id for e in meta["evidences"]
                         if e.source_type in {"LOCAL_DB", "TOOL_CALC"})
        nodes = [n.model_copy(update={"artifact_version": result.artifact_version})
                 for n in meta["judgments"]]
        return (bool(expected) and support == expected and result.evidences == meta["evidences"]
                and result.judgments == nodes and result.conflicts == meta["conflicts"])
    except (ImportError, KeyError, TypeError, ValueError, AttributeError, OSError):
        return False
