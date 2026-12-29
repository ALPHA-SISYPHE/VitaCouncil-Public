"""Bounded, durable helpers for B-side live collaboration acceptance.

The action expert in this module is a local public-protocol fixture. It reads
only public NutritionArtifact fields and reports only conflicts supported by
the supplied schedule. This does not stand in for C's action expertise.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from agents.base import BaseExpert
from agents.nutritionist import Nutritionist
from agents.registry import ExpertRegistry
from agents.risk_auditor import RiskAuditor
from core.artifacts import build_expert_result, current_artifact_id
from core.conflict_review import confirms_resolution
from core.model_client import (
    ChatCompletion,
    ModelCallManager,
    ModelConfig,
    OpenAICompatibleClient,
)
from core.schemas import (
    ActivityDay,
    BlackboardContext,
    ConflictSignal,
    EvidenceItem,
    ExpertId,
    FitnessArtifact,
    NutritionArtifact,
    UserHealthProfile,
)
from core.service import EngineService, InlineRunner


class RequestCapReached(RuntimeError):
    """Raised before an HTTP attempt would exceed the configured hard cap."""


class IncompleteNutritionPlan(ValueError):
    """Raised when a required full-week review receives incomplete meal slots."""


class DeferredScheduleNutritionFixture(Nutritionist):
    """Acceptance only: disclose the fixed schedule after the first real plan.

    The engine retains its original profile for the C-shaped protocol fixture.
    All food selection and revision still run through the real B expert.
    """

    def __init__(self, journal=None):
        super().__init__()
        self.journal = journal

    def run(self, profile, blackboard_context):
        previous = blackboard_context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        targeted = [item.conflict_id for item in blackboard_context.active_conflicts
                    if item.target_expert == ExpertId.NUTRITIONIST]
        defer = previous is None and not targeted
        supplied = profile.model_copy(deep=True, update={"fixed_schedule": []}) if defer else profile
        if self.journal is not None:
            self.journal.append({
                "event": "fixture_schedule_disclosure",
                "withheld_for_initial_plan": defer,
                "engine_fixed_schedule": [item.model_dump(mode="json") for item in profile.fixed_schedule],
                "nutrition_input_fixed_schedule": [item.model_dump(mode="json") for item in supplied.fixed_schedule],
                "has_prior_nutrition": previous is not None,
                "targeted_conflict_ids": targeted,
                "scope": "B-side acceptance fixture; real nutritionist and simulated C feedback",
            })
        return super().run(supplied, blackboard_context)


class JsonlEvidenceJournal:
    """Append evidence durably, one JSON object per line, without credentials."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @staticmethod
    def _jsonable(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, (date,)):
            return value.isoformat()
        raise TypeError(f"Unsupported evidence value: {type(value).__name__}")

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=self._jsonable,
                          allow_nan=False)
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line + "\n")
                stream.flush()
                os.fsync(stream.fileno())


class DurableRecordingClient:
    """Capture each attempted model request and response before continuing."""

    def __init__(self, client, journal: JsonlEvidenceJournal, *,
                 max_http_requests: int, expected_model: str = "ecnu-max") -> None:
        if (isinstance(max_http_requests, bool)
                or not isinstance(max_http_requests, int)
                or not 1 <= max_http_requests <= 12):
            raise ValueError("M2 request cap must be between 1 and 12")
        if getattr(client, "model", None) != expected_model:
            raise ValueError(f"Expected {expected_model} before any HTTP request")
        self._client = client
        self._journal = journal
        self._max_http_requests = max_http_requests
        self._request_count = 0
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        return self._client.model

    @property
    def request_count(self) -> int:
        with self._lock:
            return self._request_count

    def complete(self, messages, *, timeout: float) -> ChatCompletion:
        with self._lock:
            if self._request_count >= self._max_http_requests:
                raise RequestCapReached(
                    f"HTTP request cap reached ({self._max_http_requests})")
            self._request_count += 1
            attempt_number = self._request_count

        started = time.monotonic()
        self._journal.append({
            "event": "model_request",
            "attempt_number": attempt_number,
            "model": self.model,
            "timeout_seconds": timeout,
            "messages": messages,
        })
        try:
            reply = self._client.complete(messages, timeout=timeout)
        except Exception as exc:
            self._journal.append({
                "event": "model_response",
                "attempt_number": attempt_number,
                "model": self.model,
                "ok": False,
                "error_type": type(exc).__name__,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            })
            raise

        self._journal.append({
            "event": "model_response",
            "attempt_number": attempt_number,
            "model": self.model,
            "ok": True,
            "content": reply.content,
            "prompt_tokens": reply.prompt_tokens,
            "completion_tokens": reply.completion_tokens,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        })
        return reply


def build_ecnu_max_manager(journal: JsonlEvidenceJournal, *,
                           max_http_requests: int,
                           timeout: float = 120,
                           key_file: str | Path | None = None) -> tuple[ModelCallManager, DurableRecordingClient]:
    """Prepare a zero-retry ecnu-max manager (default 120s); no request is made.

    A key file is read only when its path is explicitly supplied, and its value
    is held only in the temporary process environment and client configuration.
    """
    if key_file is not None:
        from scripts.medical_model_probe import temporary_configuration

        with temporary_configuration(Path(key_file)):
            os.environ["OPENAI_MODEL"] = "ecnu-max"
            return _build_ecnu_max_manager(journal, max_http_requests=max_http_requests, timeout=timeout)
    return _build_ecnu_max_manager(journal, max_http_requests=max_http_requests, timeout=timeout)


def _build_ecnu_max_manager(journal: JsonlEvidenceJournal, *,
                            max_http_requests: int, timeout: float = 120) -> tuple[ModelCallManager, DurableRecordingClient]:
    config = ModelConfig.from_env()
    if config.model != "ecnu-max":
        raise ValueError("OPENAI_MODEL must be ecnu-max before live acceptance")
    capture = DurableRecordingClient(
        OpenAICompatibleClient(config), journal,
        max_http_requests=max_http_requests,
    )
    manager = ModelCallManager(capture, max_retries=0, timeout=timeout)
    if manager.model != "ecnu-max" or manager.max_retries != 0 or manager.timeout != timeout:
        raise RuntimeError("Live model manager limits failed preflight")
    return manager, capture


def run_start_chat_and_capture(service: EngineService, profile: UserHealthProfile,
                               journal: JsonlEvidenceJournal, *,
                               wait_timeout: float = 900) -> Any:
    """Run one chat and persist start/final snapshots; EngineService has no close()."""
    started = None
    try:
        started = service.start_chat(profile, eval_mode=True)
        journal.append({"event": "chat_started", "snapshot": started})
        completed = service.wait(started.session_id, timeout=wait_timeout)
        journal.append({"event": "chat_wait_returned", "snapshot": completed})
        return completed
    finally:
        if started is not None:
            try:
                snapshot = service.get_trace(started.session_id)
                journal.append({"event": "engine_trace_snapshot", "snapshot": snapshot})
            except Exception as exc:
                journal.append({
                    "event": "trace_capture_error",
                    "session_id": started.session_id,
                    "error_type": type(exc).__name__,
                })


def _week_completeness_issues(artifact: NutritionArtifact | None, *,
                              expected_start: str | None = None) -> list[str]:
    if not isinstance(artifact, NutritionArtifact):
        return ["营养师未交付可读取的结构化餐单。"]
    days = sorted(artifact.daily_plans)
    if len(days) != 7:
        return [f"餐单覆盖 {len(days)} 天，应为连续七天。"]
    parsed = [date.fromisoformat(key) for key in days]
    if any((parsed[index + 1] - parsed[index]).days != 1
           for index in range(len(parsed) - 1)):
        return ["餐单日期不连续。"]
    if expected_start is not None and days[0] != expected_start:
        return [f"餐单起始日为 {days[0]}，预期 {expected_start}。"]
    issues = []
    for day_key in days:
        meals = artifact.daily_plans[day_key].meals
        if len(meals) != 3:
            issues.append(f"{day_key} 有 {len(meals)} 个餐位，应为 3 个。")
        meal_slots = [getattr(meal, "meal_slot", None) for meal in meals]
        if any(slot is not None for slot in meal_slots) and set(meal_slots) != {
                "breakfast", "lunch", "dinner"}:
            issues.append(f"{day_key} 没有分别交付早餐、午餐和晚餐。")
        for index, meal in enumerate(meals):
            start = _minutes(meal.start_time)
            end = _minutes(meal.end_time)
            if start is None or end is None or end <= start:
                issues.append(f"{day_key} meals[{index}] 缺少有效具体餐时。")
    if sum(len(day.meals) for day in artifact.daily_plans.values()) != 21:
        issues.append("餐单位总数不是 21。")
    return issues


def _run_metadata() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    sources = (
        "scripts/live_collaboration_acceptance.py",
        "agents/live_risk.py",
        "agents/live_nutrition.py",
        "agents/live_runtime.py",
        "agents/skills/nutritionist.md",
        "agents/skills/risk_auditor.md",
        "agents/collaboration.py",
        "tools/nutrition_tools.py",
        "tools/meal_revision.py",
        "tools/risk_data.py",
        "core/conflict_review.py",
    )
    hashes = {}
    for relative in sources:
        path = root / relative
        if path.is_file():
            hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    return {
        "commit": commit,
        "source_sha256": hashes,
        "source_set_sha256": hashlib.sha256(
            json.dumps(hashes, sort_keys=True).encode("utf-8")
        ).hexdigest(),
    }


def _nutrition_results(snapshot):
    return sorted((item for item in snapshot.artifacts
                   if getattr(item.expert_id, "value", item.expert_id)
                   == ExpertId.NUTRITIONIST.value),
                  key=lambda item: item.artifact_version)


def _evaluate_collision(snapshot, profile: UserHealthProfile) -> dict[str, Any]:
    issues = []
    nutrition = _nutrition_results(snapshot)
    if snapshot.status != "completed":
        issues.append(f"Engine 状态为 {snapshot.status}。")
    if len(nutrition) < 2:
        issues.append(f"营养师产物版本数为 {len(nutrition)}，未形成修订前后版本。")

    schedule_conflicts = [item for item in snapshot.conflicts
                          if item.code == "SCHEDULE_COLLISION"]
    resolved = [item for item in schedule_conflicts if item.status == "RESOLVED"]
    if len(resolved) != 1:
        issues.append(f"已解决撞餐数为 {len(resolved)}，应恰为 1。")

    before = after = conflict = None
    target = None
    if len(resolved) == 1:
        conflict = resolved[0]
        before = next((item for item in nutrition
                       if item.artifact_id == conflict.target_artifact_id), None)
        after = next((item for item in nutrition
                      if item.artifact_id == conflict.resolution_artifact_id), None)
        match = re.search(r"【餐次定位】\s*(\d{4}-\d{2}-\d{2})\s*meals\[(\d+)\]",
                          conflict.description)
        if match:
            target = (match.group(1), int(match.group(2)))
        else:
            issues.append("冲突描述没有有效的日期和餐次定位。")
        if before is None or after is None:
            issues.append("冲突没有同时引用真实的修订前后营养师产物。")

    meal_comparison = None
    if before is not None and after is not None:
        old_plan, new_plan = before.structured_artifact, after.structured_artifact
        old_issues = _week_completeness_issues(
            old_plan, expected_start=profile.plan_start_date)
        new_issues = _week_completeness_issues(
            new_plan, expected_start=profile.plan_start_date)
        if old_issues:
            issues.extend(f"修订前餐单不完整：{item}" for item in old_issues)
        if new_issues:
            issues.extend(f"修订后餐单不完整：{item}" for item in new_issues)
        if not old_issues and not new_issues and target is not None:
            day_key, meal_index = target
            if day_key not in old_plan.daily_plans or meal_index not in range(3):
                issues.append("冲突定位超出完整餐单范围。")
            else:
                old_meal = old_plan.daily_plans[day_key].meals[meal_index]
                new_meal = new_plan.daily_plans[day_key].meals[meal_index]
                old_time = [old_meal.start_time, old_meal.end_time]
                new_time = [new_meal.start_time, new_meal.end_time]
                if old_time == new_time:
                    issues.append("冲突餐次的具体餐时没有改变。")
                unchanged = []
                for other_day in sorted(old_plan.daily_plans):
                    for other_index, old_other in enumerate(old_plan.daily_plans[other_day].meals):
                        if (other_day, other_index) == target:
                            continue
                        new_other = new_plan.daily_plans[other_day].meals[other_index]
                        if old_other.model_dump(mode="json") != new_other.model_dump(mode="json"):
                            unchanged.append({"date": other_day, "meal_index": other_index})
                if unchanged:
                    issues.append(f"目标餐次以外有 {len(unchanged)} 餐发生变化。")
                if not confirms_resolution(conflict, before, after, profile):
                    issues.append("core.conflict_review.confirms_resolution 未通过。")
                meal_comparison = {
                    "date": day_key,
                    "meal_index": meal_index,
                    "before": old_meal.model_dump(mode="json"),
                    "after": new_meal.model_dump(mode="json"),
                    "unchanged_other_meals": 20 - len(unchanged),
                    "other_meal_changes": unchanged,
                    "conflict_review_passed": confirms_resolution(
                        conflict, before, after, profile),
                }

        audit = getattr(after.structured_artifact, "planning_audit", {}) or {}
        if audit.get("unresolved_constraints"):
            issues.append("修订后仍有未解决的营养或饮食约束。")
        risk = next((item for item in snapshot.artifacts
                 if getattr(item.expert_id, "value", item.expert_id)
                 == ExpertId.RISK_AUDITOR.value), None)
        if risk is None:
            issues.append("缺少真实风控专家产物，无法核验饮食限制。")
        else:
            risk_artifact = risk.structured_artifact
            metadata = getattr(risk_artifact, "assessment_metadata", {}) or {}
            restrictions = metadata.get("restrictions", []) if isinstance(metadata, dict) else []
            dietary = [item for item in restrictions
                       if isinstance(item, dict) and item.get("scope") == "diet"]
            if not getattr(risk_artifact, "contraindicated_foods", []) and not dietary:
                issues.append("真实风控产物没有可核验的饮食限制。")
            upstream = audit.get("upstream_risk", {})
            if not upstream.get("dependencies"):
                issues.append("营养师修订产物没有风控上游依赖记录。")
            if upstream.get("unmapped"):
                issues.append("有风控饮食限制未映射，无法确认未违反。")
            if audit.get("constraint_violations"):
                issues.append("营养师修订产物记录了饮食约束违反。")
            excluded = set(upstream.get("excluded", []))
            for day_key, day in after.structured_artifact.daily_plans.items():
                for meal_index, meal in enumerate(day.meals):
                    food_ids = {item.get("food_id") for item in
                                (getattr(meal, "components", []) or [])
                                if isinstance(item, dict)}
                    if food_ids & excluded:
                        issues.append(f"{day_key} meals[{meal_index}] 使用了风控禁忌食材。")

        cost_rows = audit.get("daily_costs", [])
        costs_by_day = {row.get("date"): row for row in cost_rows
                        if isinstance(row, dict)}
        if set(costs_by_day) != set(after.structured_artifact.daily_plans):
            issues.append("修订后没有七天完整的费用复算记录。")
        for day_key, day in after.structured_artifact.daily_plans.items():
            amounts = [meal.cost_rmb for meal in day.meals]
            row = costs_by_day.get(day_key)
            if any(amount is None for amount in amounts) or day.total_cost_rmb is None:
                issues.append(f"{day_key} 餐费不完整，无法核验复算。")
                continue
            total = round(sum(amounts), 2)
            if round(day.total_cost_rmb, 2) != total:
                issues.append(f"{day_key} 每日总价与三餐费用合计不一致。")
            if row is None or row.get("total_cost_rmb") is None \
                    or round(row["total_cost_rmb"], 2) != total:
                issues.append(f"{day_key} 缺少匹配的费用复算行。")
            if profile.daily_budget_rmb is None or total > profile.daily_budget_rmb:
                issues.append(f"{day_key} 费用超过用户预算或预算缺失。")
        revision_log = audit.get("collaboration_revision_log", [])
        target_revision = next((row for row in reversed(revision_log)
                                if isinstance(row, dict) and target is not None
                                and row.get("date") == target[0]
                                and row.get("meal_index") == target[1]), None)
        if target_revision is None:
            issues.append("目标餐次没有可核验的修订记录。")
        else:
            trace = audit.get("tool_trace", [])
            revision_outcomes = [entry.get("result", {}) for entry in trace
                                 if isinstance(entry, dict)
                                 and entry.get("kind") == "tool_call"
                                 and entry.get("tool") == "apply_scoped_meal_revision"]
            cost_rows = [row for outcome in revision_outcomes
                         for row in outcome.get("daily_costs", [])
                         if isinstance(row, dict) and row.get("date") == target[0]]
            if not cost_rows:
                issues.append("修订工具没有返回冲突日的费用复算结果。")
            elif round(cost_rows[-1].get("total_cost_rmb", -1), 2) != round(
                    new_plan.daily_plans[target[0]].total_cost_rmb or -2, 2):
                issues.append("修订工具返回的费用与最终冲突日总价不一致。")

    quote = after.chat_message if after is not None else None
    return {
        "scenario": "collision",
        "passed": not issues,
        "issues": issues,
        "revision_turn_quote": quote,
        "meal_comparison": meal_comparison,
        "http_requests": None,
    }


def _evaluate_no_conflict(snapshot, profile: UserHealthProfile) -> dict[str, Any]:
    issues = []
    nutrition = _nutrition_results(snapshot)
    if snapshot.status != "completed":
        issues.append(f"Engine 状态为 {snapshot.status}。")
    if not nutrition:
        issues.append("没有真实营养师餐单。")
    else:
        for result in nutrition:
            issues.extend(_week_completeness_issues(
                result.structured_artifact, expected_start=profile.plan_start_date))
    fixture = next((item for item in snapshot.artifacts
                    if getattr(item.expert_id, "value", item.expert_id)
                    == ExpertId.FITNESS_SCHEDULE.value), None)
    if fixture is None or fixture.uncertainties:
        issues.append("公共协议核对没有给出完整可判断结果。")
    if any(item.code == "SCHEDULE_COLLISION" for item in snapshot.conflicts):
        issues.append("未提供固定日程的场景却产生撞餐冲突。")
    if any(getattr(item.action, "value", item.action) == "REVISE_ARTIFACT"
           for item in snapshot.dispatch_logs):
        issues.append("无冲突场景触发了餐单修订。")
    return {"scenario": "no_conflict", "passed": not issues, "issues": issues}


def _run_m2_scenario(journal_path: str | Path, *, max_http_requests: int,
                     scenario: str, live_authorized: bool = False,
                     key_file: str | Path | None = None,
                     wait_timeout: float = 900, timeout: float = 120):
    """Run one B-side scenario with the real experts and a strict local fixture."""
    if live_authorized is not True:
        raise PermissionError("A separate explicit authorization is required for live model calls")
    if scenario not in {"collision", "no_conflict"}:
        raise ValueError("Unsupported M2 acceptance scenario")

    journal = JsonlEvidenceJournal(journal_path)
    manager, capture = build_ecnu_max_manager(
        journal, max_http_requests=max_http_requests, key_file=key_file, timeout=timeout)
    journal.append({
        "event": "run_metadata",
        **_run_metadata(),
        "scenario": scenario,
        "configured_model": manager.model,
        "max_http_requests": max_http_requests,
        "max_retries": manager.max_retries,
        "timeout_seconds": manager.timeout,
    })
    registry = ExpertRegistry()
    nutritionist = DeferredScheduleNutritionFixture(journal) if scenario == "collision" else Nutritionist()
    for expert in (RiskAuditor(), nutritionist,
                   ProtocolActionFixture(require_complete_plan=True, journal=journal)):
        registry.register(expert)

    today = date.today()
    days_to_monday = (7 - today.weekday()) % 7 or 7
    start = today + timedelta(days=days_to_monday)
    tuesday = start + timedelta(days=1)
    if scenario == "collision":
        raw_text = (
            f"我体检尿酸是 470 μmol/L，最近脚踝扭伤还疼。请按每天 52 元预算，"
            f"从 {start.isoformat()} 开始安排下周食堂七天三餐。"
            "如后续发现某餐与固定日程冲突，请在饮食限制和预算内只调整那一餐，其余餐保持原样。"
        )
        fixed_schedule = [{
            "day_of_week": _WEEKDAYS[tuesday.weekday()],
            "start_time": "18:45",
            "end_time": "19:45",
            "label": "固定组会",
            "is_fixed": True,
        }]
    else:
        raw_text = (
            f"我体检尿酸是 470 μmol/L，最近脚踝扭伤还疼。请按每天 52 元预算，"
            f"从 {start.isoformat()} 开始安排下周食堂七天三餐。"
        )
        fixed_schedule = []
    profile = UserHealthProfile(
        raw_text=raw_text,
        age=35,
        plan_start_date=start.isoformat(),
        daily_budget_rmb=52,
        health_flags=["HIGH_URIC_ACID", "ANKLE_SPRAIN"],
        fixed_schedule=fixed_schedule,
    )
    service = EngineService(
        registry,
        model_manager=manager,
        runner=InlineRunner(),
        clock=lambda: start,
    )
    snapshot = run_start_chat_and_capture(
        service, profile, journal, wait_timeout=wait_timeout)
    records = manager.records(snapshot.session_id)
    if scenario == "collision":
        verdict = _evaluate_collision(snapshot, profile)
    else:
        verdict = _evaluate_no_conflict(snapshot, profile)
    verdict["http_requests"] = capture.request_count
    verdict["token_usage"] = manager.summarize(snapshot.session_id)
    journal.append({"event": "scenario_evaluation", **verdict})
    journal.append({
        "event": "acceptance_totals",
        "configured_model": manager.model,
        "actual_models": sorted({record.model for record in records}),
        "http_requests": capture.request_count,
        "request_cap": max_http_requests,
        "max_retries": manager.max_retries,
        "timeout_seconds": manager.timeout,
        "token_usage": manager.summarize(snapshot.session_id),
        "session_id": snapshot.session_id,
        "session_status": snapshot.status,
        "scenario_passed": verdict["passed"],
    })
    return snapshot


def run_m2_collision_acceptance(journal_path: str | Path, *,
                                max_http_requests: int,
                                live_authorized: bool = False,
                                key_file: str | Path | None = None,
                                wait_timeout: float = 900, timeout: float = 120):
    """Run a synthetic M2 collision only after a separate live-call approval.

    The default refuses before reading credentials or making a request. This
    helper does not claim to run C's implementation; it substitutes the local
    public-protocol fixture while using the real B experts and EngineService.
    """
    return _run_m2_scenario(
        journal_path, max_http_requests=max_http_requests, scenario="collision",
        live_authorized=live_authorized, key_file=key_file,
        wait_timeout=wait_timeout, timeout=timeout,
    )


def run_m2_no_conflict_acceptance(journal_path: str | Path, *,
                                  max_http_requests: int,
                                  live_authorized: bool = False,
                                  key_file: str | Path | None = None,
                                  wait_timeout: float = 900, timeout: float = 120):
    """Run a full-plan no-conflict check with the same live-call protections."""
    return _run_m2_scenario(
        journal_path, max_http_requests=max_http_requests, scenario="no_conflict",
        live_authorized=live_authorized, key_file=key_file,
        wait_timeout=wait_timeout, timeout=timeout,
    )


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _minutes(clock: str) -> int | None:
    try:
        hour, minute = (int(part) for part in clock.split(":"))
    except (AttributeError, TypeError, ValueError):
        return None
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        return None
    return hour * 60 + minute


def _fixed_interval_for_day(slot, meal_weekday: str) -> tuple[int, int] | None:
    start = _minutes(slot.start_time)
    end = _minutes(slot.end_time)
    if start is None or end is None:
        return None
    if slot.day_of_week == meal_weekday:
        return start, end if slot.end_day_of_week is None else end + 1440
    if slot.end_day_of_week == meal_weekday:
        return 0, end
    return None


class ProtocolActionFixture(BaseExpert):
    """Emit only public-protocol conflicts supported by actual meal intervals."""

    expert_id = ExpertId.FITNESS_SCHEDULE

    def __init__(self, *, require_complete_plan: bool = False,
                 journal: JsonlEvidenceJournal | None = None) -> None:
        self.require_complete_plan = require_complete_plan
        self.journal = journal

    def run(self, profile: UserHealthProfile,
            blackboard_context: BlackboardContext):
        entry = blackboard_context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        nutrition = (entry.structured_artifact
                     if entry is not None and isinstance(entry.structured_artifact, NutritionArtifact)
                     else None)
        uncertainties: list[str] = []
        completeness = _week_completeness_issues(
            nutrition, expected_start=profile.plan_start_date)
        if self.journal is not None:
            self.journal.append({
                "event": "protocol_fixture_plan_check",
                "artifact_id": entry.artifact_id if entry is not None else None,
                "day_count": len(nutrition.daily_plans) if nutrition is not None else 0,
                "meal_count": sum(len(day.meals) for day in nutrition.daily_plans.values())
                if nutrition is not None else 0,
                "issues": completeness,
                "complete": not completeness,
            })
        if self.require_complete_plan and completeness:
            raise IncompleteNutritionPlan("；".join(completeness))
        overlaps: list[tuple[str, int, Any, int]] = []

        if nutrition is None:
            start = date.fromisoformat(profile.plan_start_date or date.today().isoformat())
            dates = []
            uncertainties.append("未提供可读取的营养师七日餐单，无法核对固定安排。")
        else:
            dates = sorted(nutrition.daily_plans)
            if len(dates) != 7 or any(
                (date.fromisoformat(dates[index + 1]) - date.fromisoformat(dates[index])).days != 1
                for index in range(len(dates) - 1)
            ):
                uncertainties.append("营养师餐单日期不连续，不能完整核对固定安排。")
            if any(len(nutrition.daily_plans[day].meals) != 3 for day in dates):
                uncertainties.append("有日期未提供完整三餐，不能据此确认整周无冲突。")

            for day_key in dates:
                day = nutrition.daily_plans[day_key]
                meal_date = date.fromisoformat(day_key)
                weekday = _WEEKDAYS[meal_date.weekday()]
                for meal_index, meal in enumerate(day.meals):
                    meal_start, meal_end = _minutes(meal.start_time), _minutes(meal.end_time)
                    if meal_start is None or meal_end is None or meal_end <= meal_start:
                        uncertainties.append(
                            f"{day_key} meals[{meal_index}] 时段无法解析，未将其判为无冲突。")
                        continue
                    for fixed_index, slot in enumerate(profile.fixed_schedule):
                        if not slot.is_fixed:
                            continue
                        fixed = _fixed_interval_for_day(slot, weekday)
                        if fixed is None:
                            continue
                        fixed_start, fixed_end = fixed
                        if max(meal_start, fixed_start) < min(meal_end, fixed_end):
                            overlaps.append((day_key, meal_index, meal, fixed_index))

        artifact_days = dates if nutrition is not None else [
            (start + timedelta(days=index)).isoformat()
            for index in range(7)
        ]
        activity = FitnessArtifact(daily_totals={day: ActivityDay(
            estimated_exercise_kcal_per_day=None,
            total_tdee_kcal=None,
            sleep_hours_per_day=None,
            sleep_guard_passed=None,
        ) for day in artifact_days})

        evidence_id = current_artifact_id() + ".public_meal_time_scan"
        evidence = [EvidenceItem(
            evidence_id=evidence_id,
            source_type="TOOL_CALC",
            source_ref=(entry.artifact_id + ".structured_artifact.daily_plans"
                        if entry is not None else "nutritionist.daily_plans"),
            snippet="本地协议夹具仅读取公共餐单日期、索引和餐时，并与固定安排逐项比较。",
            created_by=self.expert_id,
            verification_status="VERIFIED" if nutrition is not None else "PENDING",
        )]
        schedule_evidence_ids = []
        if profile.fixed_schedule:
            for fixed_index, slot in enumerate(profile.fixed_schedule):
                schedule_evidence_id = current_artifact_id() + f".fixed_schedule_input_{fixed_index}"
                schedule_evidence_ids.append(schedule_evidence_id)
                evidence.append(EvidenceItem(
                    evidence_id=schedule_evidence_id,
                    source_type="USER_INPUT",
                    source_ref=f"profile.fixed_schedule[{fixed_index}]",
                    snippet=(f"{slot.day_of_week} {slot.start_time}–{slot.end_time} "
                             f"{slot.label}; is_fixed={slot.is_fixed}"),
                    created_by=self.expert_id,
                    verification_status="VERIFIED",
                ))
        else:
            schedule_evidence_id = current_artifact_id() + ".no_fixed_schedule_input"
            schedule_evidence_ids.append(schedule_evidence_id)
            evidence.append(EvidenceItem(
                evidence_id=schedule_evidence_id,
                source_type="USER_INPUT",
                source_ref="profile.fixed_schedule",
                snippet="本次画像未提供固定日程。",
                created_by=self.expert_id,
                verification_status="VERIFIED",
            ))
        conflicts = []
        for sequence, (day_key, meal_index, meal, fixed_index) in enumerate(overlaps):
            slot = profile.fixed_schedule[fixed_index]
            meal_evidence_id = current_artifact_id() + f".meal_overlap_{sequence}"
            fixed_evidence_id = current_artifact_id() + f".fixed_schedule_{fixed_index}_{sequence}"
            evidence.extend([
                EvidenceItem(
                    evidence_id=meal_evidence_id,
                    source_type="TOOL_CALC",
                    source_ref=f"{entry.artifact_id}.structured_artifact.daily_plans.{day_key}.meals[{meal_index}]",
                    snippet=f"餐次时段 {meal.start_time}–{meal.end_time} 与固定安排重叠。",
                    created_by=self.expert_id,
                    verification_status="VERIFIED",
                ),
                EvidenceItem(
                    evidence_id=fixed_evidence_id,
                    source_type="USER_INPUT",
                    source_ref=f"profile.fixed_schedule[{fixed_index}]",
                    snippet=(f"{slot.day_of_week} {slot.start_time}–{slot.end_time} "
                             f"{slot.label}"),
                    created_by=self.expert_id,
                    verification_status="VERIFIED",
                ),
            ])
            conflicts.append(ConflictSignal(
                conflict_id=current_artifact_id() + f".meal_collision_{sequence}",
                code="SCHEDULE_COLLISION",
                severity="MEDIUM",
                raised_by=self.expert_id,
                description=(f"【餐次定位】 {day_key} meals[{meal_index}] "
                             f"{meal.start_time}–{meal.end_time} 【固定安排】"
                             f"fixed_schedule[{fixed_index}] {slot.label} "
                             f"{slot.day_of_week} {slot.start_time}–{slot.end_time}"),
                suggested_resolution="请在原约束内调整该餐并保留其他餐次。",
                evidence_ids=[meal_evidence_id, fixed_evidence_id],
                target_expert=ExpertId.NUTRITIONIST,
                target_artifact_id=entry.artifact_id,
            ))

        complete_plan = (nutrition is not None and not uncertainties
                         and len(artifact_days) == 7)
        judgments = []
        approved_evidence_ids = []
        if complete_plan:
            judgments.append({
                "node_id": current_artifact_id() + ".public_schedule_review",
                "topic": "餐时与固定安排",
                "claim": (f"公共餐单共发现 {len(conflicts)} 个餐时重叠。"
                          if conflicts else "已核对公共餐单，未发现固定安排重叠。"),
                "evidence_ids": [evidence_id, *schedule_evidence_ids],
                "depends_on_constraints": ["nutritionist.daily_plans", "fixed_schedule"],
            })
            approved_evidence_ids.extend([evidence_id, *schedule_evidence_ids])

        if nutrition is None:
            message = "未读取到当前营养师餐单，无法核对固定安排。"
        elif uncertainties:
            message = (f"已依据公共字段定位 {len(conflicts)} 个已确认重叠；"
                       "因餐单信息不完整，不能判断整周无冲突。")
        elif conflicts:
            message = f"已依据公共餐单与固定安排定位 {len(conflicts)} 个时间重叠。"
        else:
            message = "已核对完整七日公共餐单，未发现固定安排时间重叠。"

        return build_expert_result(
            self.expert_id,
            activity,
            message,
            evidences=evidence,
            judgments=judgments,
            conflicts=conflicts,
            uncertainties=uncertainties,
            artifact_evidence_ids=approved_evidence_ids,
        )


__all__ = [
    "DurableRecordingClient",
    "IncompleteNutritionPlan",
    "JsonlEvidenceJournal",
    "ProtocolActionFixture",
    "RequestCapReached",
    "build_ecnu_max_manager",
    "run_m2_collision_acceptance",
    "run_m2_no_conflict_acceptance",
    "run_start_chat_and_capture",
    "_week_completeness_issues",
]
