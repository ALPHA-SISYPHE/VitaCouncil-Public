"""Verify a stop-only result through C's safety tool, without any model calls."""
from core.artifacts import ArtifactSlot, artifact_scope
from core.schemas import ExpertId


def check_red_flag(profile, context, result, support):
    try:
        from agents.live_fitness import execute_tool, week_dates, _no_plan_result

        plan = result.structured_artifact
        check = plan.planning_audit["red_flag_check"]
        if check["tool"] != "check_exercise_red_flags" or plan.exercise_sessions:
            return False
        state = {}
        replay = execute_tool("check_exercise_red_flags", check["arguments"], profile, context, state=state)
        if (replay.get("status") != "red_flag" or replay.get("must_stop_exercise") is not True
                or not state.get("red_flag") or not state.get("red_flag_audit")):
            return False
        slot = ArtifactSlot(ExpertId.FITNESS_SCHEDULE, result.artifact_id,
                            result.artifact_version, result.revised_from)
        with artifact_scope(slot):
            expected = _no_plan_result(profile, context, week_dates(profile, context),
                                       "排程安全复核", "red_flag", [], red_flag_check=state["red_flag_audit"])
        return (bool(support) and support == slot.approved_evidence
                and expected.structured_artifact == plan and expected.evidences == result.evidences
                and result.judgments == expected.judgments and not result.conflicts
                and bool(check.get("quote_evidence_ids"))
                and set(check["quote_evidence_ids"]) <= {
                    e.evidence_id for e in expected.evidences
                    if e.source_type == "USER_INPUT" and e.snippet.strip()
                })
    except (LookupError, TypeError, ValueError, AttributeError, OSError, ImportError):
        return False