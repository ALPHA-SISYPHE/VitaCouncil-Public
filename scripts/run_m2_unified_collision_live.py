"""Run one capped M2 three-expert collision acceptance against ecnu-max."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.registry import ExpertRegistry, create_real_registry
from core.model_client import (
    ChatCompletion,
    ModelCallManager,
    ModelConfig,
    OpenAICompatibleClient,
    redact,
)
from core.schemas import (
    ExpertId, LabMetric, NutritionArtifact, RiskArtifact, SessionSnapshot, UserHealthProfile,
)
from core.service import EngineService, InlineRunner
from eval.trace_audit import audit_snapshot
from examples.fitness_live_probe import configure_model_for_probe


START = date(2026, 12, 21)
MAX_HTTP_REQUESTS = 20
REQUEST_TIMEOUT_SECONDS = 120.0
OUTPUT_DIR = Path("eval/m2_unified_3d02ecd_20261221_run2")


class RequestBudgetExceeded(RuntimeError):
    """Raised before a network call when the request budget is exhausted."""


class HardLimitClient:
    """Count actual client attempts and reject any call after the hard cap."""

    def __init__(self, client: Any, *, limit: int = MAX_HTTP_REQUESTS) -> None:
        self.client = client
        self.limit = limit
        self.model = client.model
        self.requests: list[dict[str, Any]] = []
        self.blocked_calls = 0

    def complete(self, messages: list[dict[str, str]], *, timeout: float) -> ChatCompletion:
        if len(self.requests) >= self.limit:
            self.blocked_calls += 1
            raise RequestBudgetExceeded(f"HTTP 请求硬上限 {self.limit} 已达到")

        record: dict[str, Any] = {
            "request_number": len(self.requests) + 1,
            "model": self.model,
            "timeout_seconds": timeout,
            "started_at": date_time_now(),
            "latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "ok": False,
            "error": None,
        }
        started = time.perf_counter()
        self.requests.append(record)
        try:
            completion = self.client.complete(messages, timeout=timeout)
        except Exception as exc:
            record["error"] = redact(f"{type(exc).__name__}: {exc}")
            raise
        else:
            record["prompt_tokens"] = completion.prompt_tokens
            record["completion_tokens"] = completion.completion_tokens
            if completion.prompt_tokens is not None and completion.completion_tokens is not None:
                record["total_tokens"] = completion.prompt_tokens + completion.completion_tokens
            record["ok"] = True
            return completion
        finally:
            record["latency_ms"] = int((time.perf_counter() - started) * 1000)


class FirstNutritionScheduleMaskRegistry:
    """Hide fixed slots only from the first nutritionist invocation."""

    def __init__(self, registry: ExpertRegistry) -> None:
        self.registry = registry
        self.nutritionist_calls = 0
        self.profile_schedule_counts: list[dict[str, Any]] = []

    def invoke(self, expert_id, profile, blackboard_context):
        target = ExpertId(expert_id)
        passed_profile = profile
        if target == ExpertId.NUTRITIONIST:
            self.nutritionist_calls += 1
            is_initial = self.nutritionist_calls == 1
            if is_initial:
                passed_profile = profile.model_copy(deep=True, update={"fixed_schedule": []})
            self.profile_schedule_counts.append({
                "nutritionist_call": self.nutritionist_calls,
                "initial_call": is_initial,
                "fixed_schedule_count": len(passed_profile.fixed_schedule),
            })
        return self.registry.invoke(target, passed_profile, blackboard_context)


def date_time_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def make_profile() -> UserHealthProfile:
    """Create the fixed Monday-start case with its meeting only in structured data."""
    from core.schemas import ScheduleSlot

    return UserHealthProfile(
        raw_text=(
            "请从2026年12月21日开始安排下周七天的饮食和日常活动。我35岁，男性，175厘米、70公斤。"
            "体检血尿酸是470 μmol/L，目前没有关节疼痛、红肿或活动不适。每天餐费预算52元，平时主要在食堂吃饭，不吃牛肉。"
            "我通常23:00睡觉、07:00起床。运动主要安排在家里或操场，没有健身器械，希望项目温和、多样，方便坚持。"
        ),
        plan_start_date=START.isoformat(),
        age=35,
        sex="male",
        height_cm=175.0,
        weight_kg=70.0,
        daily_budget_rmb=52.0,
        labs=[LabMetric(name="血尿酸", value=470.0, unit="μmol/L")],
        health_flags=["HIGH_URIC_ACID"],
        sleep_window="23:00-07:00",
        constraints=["主要在食堂就餐", "不吃牛肉", "运动以居家或操场、无器械为主"],
        goals=["安排下周七天饮食和日常活动", "控制餐费并保持饮食均衡"],
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="18:00", end_time="19:30",
            label="固定组会", is_fixed=True,
        )],
    )


def _expert_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _meal_rows(artifact: NutritionArtifact | None) -> dict[tuple[str, int], dict[str, Any]]:
    if artifact is None:
        return {}
    return {
        (day, index): meal.model_dump(mode="json")
        for day, plan in artifact.daily_plans.items()
        for index, meal in enumerate(plan.meals)
    }


def evaluate_snapshot(snapshot: SessionSnapshot) -> dict[str, Any]:
    """Combine the generic trace audit with the acceptance-specific closure checks."""
    issues: list[str] = []
    audit = audit_snapshot(snapshot)
    artifacts_by_expert: dict[str, list[Any]] = {}
    for artifact in snapshot.artifacts:
        artifacts_by_expert.setdefault(_expert_value(artifact.expert_id), []).append(artifact)
    for values in artifacts_by_expert.values():
        values.sort(key=lambda item: item.artifact_version)

    risk_versions = artifacts_by_expert.get(ExpertId.RISK_AUDITOR.value, [])
    nutrition_versions = artifacts_by_expert.get(ExpertId.NUTRITIONIST.value, [])
    fitness_versions = artifacts_by_expert.get(ExpertId.FITNESS_SCHEDULE.value, [])
    if snapshot.status != "completed":
        issues.append(f"会话状态为 {snapshot.status}，应为 completed")
    if not risk_versions or not isinstance(risk_versions[0].structured_artifact, RiskArtifact):
        issues.append("缺少真实风控产物")
    elif not risk_versions[0].structured_artifact.contraindicated_foods:
        issues.append("风控产物没有给出高尿酸相关饮食限制")
    risk_verification = {"verify_claim_passed": False, "adopted_diet_judgments": []}
    if risk_versions:
        risk_artifact_id = risk_versions[0].artifact_id
        verify_events = [
            item for item in snapshot.dispatch_logs
            if _expert_value(item.action) == "VERIFY_CLAIM"
            and item.result_artifact_id == risk_artifact_id
        ]
        adopted_diet = [
            judgment.node_id for judgment in snapshot.judgments
            if _expert_value(judgment.owner) == ExpertId.RISK_AUDITOR.value
            and judgment.topic == "uric_acid.diet"
            and judgment.status in {"ADOPTED", "PRESERVED"}
        ]
        risk_verification = {
            "verify_claim_passed": bool(verify_events) and bool(adopted_diet),
            "verify_claim_events": [item.model_dump(mode="json") for item in verify_events],
            "adopted_diet_judgments": adopted_diet,
        }
        if not risk_verification["verify_claim_passed"]:
            issues.append("风控高尿酸饮食判断没有通过 A 的 VERIFY_CLAIM 并进入采纳状态")
    if len(nutrition_versions) < 2:
        issues.append("营养师没有交付 v1 到 v2 的真实修订链")
    if not fitness_versions:
        issues.append("缺少真实 C 行动专家产物")
    if snapshot.final_plan is None:
        issues.append("缺少 final_plan")
    elif snapshot.final_plan.meal_plan is None or snapshot.final_plan.exercise_and_schedule is None:
        issues.append("final_plan 缺少餐单或行动安排")

    meal_diff: dict[str, Any] | None = None
    if nutrition_versions:
        latest = nutrition_versions[-1].structured_artifact
        if isinstance(latest, NutritionArtifact):
            days = sorted(latest.daily_plans)
            count = sum(len(day.meals) for day in latest.daily_plans.values())
            if len(days) != 7 or count != 21:
                issues.append(f"最终营养产物为 {len(days)} 天、{count} 餐，应为七天21餐")
        if len(nutrition_versions) >= 2:
            before_result, after_result = nutrition_versions[-2], nutrition_versions[-1]
            before = _meal_rows(before_result.structured_artifact)
            after = _meal_rows(after_result.structured_artifact)
            changed = [key for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]
            meal_diff = {
                "from_artifact_id": before_result.artifact_id,
                "to_artifact_id": after_result.artifact_id,
                "revised_from": after_result.revised_from,
                "changed_meals": [
                    {"date": day, "meal_index": index,
                     "before": before.get((day, index)), "after": after.get((day, index))}
                    for day, index in changed
                ],
                "unchanged_meals": len(set(before) & set(after)) - len(changed),
                "compared_meals": len(set(before) & set(after)),
            }
            if after_result.revised_from != before_result.artifact_id:
                issues.append("营养师 v2 的 revised_from 没有指向 v1")
            if len(changed) != 1:
                issues.append(f"营养师修订改动了 {len(changed)} 餐，应只改一餐")
            elif changed[0][0] != "2026-12-22":
                issues.append(f"改动餐次落在 {changed[0][0]}，应为周二 2026-12-22")
            if len(set(before) & set(after)) != 21 or len(changed) != 1:
                issues.append("营养师 v1/v2 未能核实其余20餐逐字段保留")

    schedule_conflicts = [
        conflict for conflict in snapshot.conflicts
        if _expert_value(conflict.code) == "SCHEDULE_COLLISION"
    ]
    if not schedule_conflicts:
        issues.append("没有发现 C 提交的 SCHEDULE_COLLISION 冲突")
    resolved = [item for item in schedule_conflicts if item.status == "RESOLVED"]
    if not resolved:
        issues.append("撞餐冲突没有进入 RESOLVED 状态")
    if resolved and not any(item.resolution_artifact_id for item in resolved):
        issues.append("撞餐冲突缺少 resolution_artifact_id")

    audit_failures = list(audit["audit"]["failures"])
    issues.extend(f"trace_audit: {item}" for item in audit_failures)
    issues = list(dict.fromkeys(issues))
    return {
        "passed": not issues,
        "issues": issues,
        "session_id": snapshot.session_id,
        "status": snapshot.status,
        "elapsed_ms": snapshot.elapsed_ms,
        "experts": {
            "risk_artifacts": len(risk_versions),
            "nutrition_versions": [
                {"artifact_id": item.artifact_id, "version": item.artifact_version,
                 "revised_from": item.revised_from}
                for item in nutrition_versions
            ],
            "fitness_artifacts": len(fitness_versions),
        },
        "risk_review": risk_verification,
        "meal_revision": meal_diff,
        "schedule_conflicts": [item.model_dump(mode="json") for item in schedule_conflicts],
        "tokens": snapshot.total_token_usage.model_dump(mode="json"),
        "trace_audit": audit["audit"],
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_live_acceptance(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    credential_source = configure_model_for_probe()
    config = ModelConfig.from_env()
    if config.model != "ecnu-max":
        raise ValueError("统一 M2 验收只允许使用 ecnu-max")

    client = HardLimitClient(OpenAICompatibleClient(config), limit=MAX_HTTP_REQUESTS)
    manager = ModelCallManager(client=client, max_retries=0, timeout=REQUEST_TIMEOUT_SECONDS)
    registry = FirstNutritionScheduleMaskRegistry(create_real_registry())
    profile = make_profile()
    service = EngineService(
        registry, model_manager=manager, runner=InlineRunner(), clock=lambda: START,
    )
    snapshot: SessionSnapshot | None = None
    session_id: str | None = None
    run_error: str | None = None
    try:
        started = service.start_chat(profile, eval_mode=True)
        session_id = started.session_id
        snapshot = service.wait(session_id, timeout=900.0)
    except Exception as exc:
        run_error = redact(f"{type(exc).__name__}: {exc}")
        if session_id is not None:
            try:
                snapshot = service.get_trace(session_id)
            except Exception:
                pass
    finally:
        if snapshot is not None:
            _write_json(output_dir / "snapshot.json", snapshot.model_dump(mode="json"))
        ledger = {
            "model": config.model,
            "credential_source": "local configuration loaded into this process; value omitted",
            "max_http_requests": MAX_HTTP_REQUESTS,
            "timeout_seconds": REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
            "http_request_count": len(client.requests),
            "budget_blocked_calls": client.blocked_calls,
            "calls": client.requests,
            "session_usage": manager.summarize(session_id).model_dump(mode="json") if session_id else None,
            "nutritionist_profile_schedule_counts": registry.profile_schedule_counts,
            "run_error": run_error,
        }
        _write_json(output_dir / "ledger.json", ledger)

    if snapshot is None:
        return {
            "passed": False,
            "issues": [run_error or "没有取得会话快照"],
            "model": config.model,
            "credential_source": credential_source,
            "http_request_count": len(client.requests),
            "ledger_path": str(output_dir / "ledger.json"),
        }
    report = evaluate_snapshot(snapshot)
    report.update({
        "model": config.model,
        "http_request_count": len(client.requests),
        "budget_blocked_calls": client.blocked_calls,
        "prompt_tokens": snapshot.total_token_usage.prompt_tokens,
        "completion_tokens": snapshot.total_token_usage.completion_tokens,
        "total_tokens": snapshot.total_token_usage.total_tokens,
        "snapshot_path": str(output_dir / "snapshot.json"),
        "ledger_path": str(output_dir / "ledger.json"),
    })
    if run_error:
        report["issues"] = list(dict.fromkeys([*report["issues"], run_error]))
        report["passed"] = False
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)
    try:
        report = run_live_acceptance(args.out_dir)
    except Exception as exc:
        report = {
            "passed": False,
            "issues": [redact(f"{type(exc).__name__}: {exc}")],
            "model": "ecnu-max",
            "http_request_count": 0,
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
