"""M2 三专家真实 ecnu-max 群聊验收命令行。

默认读取当前进程的 OPENAI_* 环境变量；密钥缺失时安全读取项目根目录
APIkey.txt，仅写入当前进程。脚本不会打印密钥，只有三位专家、最终餐单、
最终行动表及关键业务校验全部通过时才返回退出码 0。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.fitness_schedule import load_exercise_library
from agents.registry import create_real_registry
from core.model_client import ModelCallManager, redact
from core.schemas import (
    ExpertId,
    FitnessArtifact,
    NutritionArtifact,
    ScheduleSlot,
    SessionSnapshot,
    UserHealthProfile,
)
from core.service import EngineService, InlineRunner
from examples.fitness_live_probe import configure_model_for_probe

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
REQUIRED_EXPERTS = (
    ExpertId.RISK_AUDITOR,
    ExpertId.NUTRITIONIST,
    ExpertId.FITNESS_SCHEDULE,
)
FAILURE_MARKERS = (
    "离线规则兜底",
    "模型调用失败",
    "模型配置缺失",
    "调用上限",
    "重复错误已停止",
    "未完成自然语言语义理解",
)


def next_monday(today: date | None = None) -> date:
    current = today or date.today()
    offset = (7 - current.weekday()) % 7 or 7
    return current + timedelta(days=offset)


def make_acceptance_profile(start: date | None = None) -> UserHealthProfile:
    """构造覆盖三专家协作、餐时、固定安排、睡眠与混合资源的 M2 场景。"""
    start = start or next_monday()
    fixed = ScheduleSlot(
        day_of_week="Tue",
        start_time="19:00",
        end_time="20:00",
        label="固定组会",
        is_fixed=True,
    )
    return UserHealthProfile(
        raw_text=(
            f"请从{start.isoformat()}开始安排下周七天饮食和运动。我35岁，男，身高175cm，"
            "体重70kg，体检血尿酸470 μmol/L，没有关节不适，也没有胸痛、胸闷、头晕或呼吸困难。"
            "每天饮食预算52元，主要吃食堂，不吃牛肉。每天23:00到07:00睡觉；"
            "周二19:00到20:00有固定组会；家里有一个可选游泳池和跑步机，但我完全不希望只能做水中运动，"
            "想要每天多几个动作、内容更多元。"
        ),
        plan_start_date=start.isoformat(),
        age=35,
        sex="male",
        height_cm=175.0,
        weight_kg=70.0,
        daily_budget_rmb=52.0,
        health_flags=["HIGH_URIC_ACID"],
        sleep_window="23:00-07:00",
        constraints=["主要吃食堂", "不吃牛肉"],
        goals=["规律运动", "饮食预算内均衡三餐"],
        fixed_schedule=[fixed],
    )


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def _overlaps(start: int, end: int, other_start: int, other_end: int) -> bool:
    return start < other_end and other_start < end


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def profile_start(profile: UserHealthProfile) -> date:
    return date.fromisoformat(profile.plan_start_date) if profile.plan_start_date else date.today()


def evaluate_snapshot(
    snapshot: SessionSnapshot,
    profile: UserHealthProfile,
) -> dict[str, Any]:
    """按 M2 交付门槛检查真实群聊快照，并返回无密钥的可审计摘要。"""
    issues: list[str] = []
    artifacts = list(snapshot.artifacts)
    by_expert: dict[ExpertId, list[Any]] = defaultdict(list)
    for result in artifacts:
        by_expert[ExpertId(_value(result.expert_id))].append(result)

    if snapshot.status != "completed":
        issues.append(f"会话状态为 {snapshot.status}，不是 completed")
    if snapshot.final_plan is None:
        issues.append("缺少最终综合方案 final_plan")
    for expert in REQUIRED_EXPERTS:
        if not by_expert[expert]:
            issues.append(f"缺少 {expert.value} 产物")

    invoked = {
        ExpertId(_value(item.target_expert))
        for item in snapshot.dispatch_logs
        if item.target_expert is not None
    }
    for expert in REQUIRED_EXPERTS:
        if expert not in invoked:
            issues.append(f"调度记录未调用 {expert.value}")

    latest = {expert: results[-1] for expert, results in by_expert.items() if results}
    for expert in REQUIRED_EXPERTS:
        result = latest.get(expert)
        if result is not None and result.token_usage.llm_calls < 1:
            issues.append(f"{expert.value} 没有真实模型调用记录")

    meal_plan = snapshot.final_plan.meal_plan if snapshot.final_plan else None
    meal_report: dict[str, Any] = {
        "present": isinstance(meal_plan, NutritionArtifact),
        "days": 0,
        "meals": 0,
    }
    start = profile_start(profile)
    expected_days = [(start + timedelta(days=index)).isoformat() for index in range(7)]
    if isinstance(meal_plan, NutritionArtifact):
        days = sorted(meal_plan.daily_plans)
        meal_count = sum(len(meal_plan.daily_plans[day].meals) for day in days)
        meal_report.update(days=len(days), meals=meal_count)
        if days != expected_days:
            issues.append("最终餐单未覆盖从规划首日开始的连续七天")
        for day in days:
            meals = meal_plan.daily_plans[day].meals
            if len(meals) != 3:
                issues.append(f"最终餐单 {day} 有 {len(meals)} 餐，应为 3 餐")
            slots = [getattr(meal, "meal_slot", None) for meal in meals]
            if any(slot is not None for slot in slots) and slots != [
                "breakfast", "lunch", "dinner"
            ]:
                issues.append(f"最终餐单 {day} 未按早餐/午餐/晚餐交付")
    elif snapshot.final_plan is not None:
        issues.append("最终方案未发布结构化餐单")

    action_plan = (
        snapshot.final_plan.exercise_and_schedule if snapshot.final_plan else None
    )
    action_report: dict[str, Any] = {
        "present": isinstance(action_plan, FitnessArtifact),
        "mode": None,
        "sessions": 0,
        "covered_days": 0,
        "multi_action_days": 0,
        "unique_exercises": [],
        "non_pool_exercises": [],
        "nutrition_linked_evidence": 0,
    }
    action_result = latest.get(ExpertId.FITNESS_SCHEDULE)
    if isinstance(action_plan, FitnessArtifact) and action_result is not None:
        raw_action = action_result.structured_artifact
        audit = getattr(raw_action, "planning_audit", {})
        audit = audit if isinstance(audit, dict) else {}
        mode = audit.get("mode")
        sessions = list(action_plan.exercise_sessions)
        by_weekday: dict[str, list[Any]] = defaultdict(list)
        for session in sessions:
            by_weekday[session.day_of_week].append(session)
        library = {item["name"]: item for item in load_exercise_library()["exercises"]}
        unique_names = sorted({session.label for session in sessions})
        non_pool = sorted(
            name for name in unique_names
            if library.get(name, {}).get("equipment") != "pool"
        )
        nutrition_evidence = [
            item for item in action_result.evidences
            if str(item.source_ref).startswith("nutritionist:")
        ]
        covered_days = sum(bool(by_weekday[weekday]) for weekday in WEEKDAYS)
        multi_action_days = sum(len(by_weekday[weekday]) >= 2 for weekday in WEEKDAYS)
        action_report.update(
            mode=mode,
            sessions=len(sessions),
            covered_days=covered_days,
            multi_action_days=multi_action_days,
            unique_exercises=unique_names,
            non_pool_exercises=non_pool,
            nutrition_linked_evidence=len(nutrition_evidence),
        )

        if mode != "model_tool_loop":
            issues.append(f"行动产物不是 LLM 工具循环模式：{mode!r}")
        if covered_days != 7:
            issues.append(f"行动表只覆盖 {covered_days} 天，应为 7 天")
        if multi_action_days != 7:
            issues.append(
                f"只有 {multi_action_days} 天安排了两个及以上动作；本次明确要求每天多元组合"
            )
        if len(unique_names) < 4:
            issues.append(f"整周仅 {len(unique_names)} 种动作，未体现多元要求")
        if not non_pool:
            issues.append("行动表只使用了泳池动作，把可选泳池误当成排他限制")
        if len(nutrition_evidence) < 7:
            issues.append("行动专家未留下按日期读取营养餐时的证据")
        spoken = " ".join([action_result.chat_message, *action_result.uncertainties])
        warning_text = " ".join(str(item) for item in (audit.get("warnings") or []))
        if any(marker in f"{spoken} {warning_text}" for marker in FAILURE_MARKERS):
            issues.append("行动结果含模型失败或离线降级标记")

        allowed = audit.get("constraints", {}).get("allowed_resources", [])
        if isinstance(allowed, list) and allowed:
            has_none = any(
                isinstance(item, dict) and item.get("equipment") == "none"
                for item in allowed
            )
            if not has_none:
                issues.append("行动约束未把无器械常规动作列为可用资源")

        for day_key in expected_days:
            day = date.fromisoformat(day_key)
            weekday = WEEKDAYS[day.weekday()]
            daily_meals = []
            if isinstance(meal_plan, NutritionArtifact):
                daily = meal_plan.daily_plans.get(day_key)
                daily_meals = daily.meals if daily is not None else []
            for session in by_weekday[weekday]:
                start_min = _minutes(session.start_time)
                end_min = _minutes(session.end_time)
                for slot in profile.fixed_schedule:
                    if slot.day_of_week == weekday and _overlaps(
                        start_min, end_min, _minutes(slot.start_time), _minutes(slot.end_time)
                    ):
                        issues.append(f"{day_key} {session.label} 与固定安排 {slot.label} 重叠")
                for meal in daily_meals:
                    meal_end = _minutes(meal.end_time)
                    if _overlaps(start_min, end_min, _minutes(meal.start_time), meal_end) or _overlaps(
                        start_min, end_min, meal_end, meal_end + 60
                    ):
                        issues.append(f"{day_key} {session.label} 与餐时或餐后 1 小时保护重叠")
                if profile.sleep_window:
                    sleep_start_text, sleep_end_text = profile.sleep_window.split("-")
                    sleep_start = _minutes(sleep_start_text)
                    sleep_end = _minutes(sleep_end_text)
                    if sleep_end <= sleep_start:
                        in_sleep = (
                            _overlaps(start_min, end_min, 0, sleep_end)
                            or _overlaps(start_min, end_min, sleep_start, 24 * 60)
                        )
                    else:
                        in_sleep = _overlaps(start_min, end_min, sleep_start, sleep_end)
                    guard_start = sleep_start - 120
                    in_guard = (
                        _overlaps(start_min, end_min, guard_start, sleep_start)
                        if guard_start >= 0 else False
                    )
                    if in_sleep or in_guard:
                        issues.append(f"{day_key} {session.label} 与睡眠或睡前 2 小时保护重叠")
    elif snapshot.final_plan is not None:
        issues.append("最终方案未发布结构化行动表")

    unresolved = list(snapshot.final_plan.unresolved_conflicts) if snapshot.final_plan else []
    if unresolved:
        issues.append(f"仍有 {len(unresolved)} 个未解决冲突")

    issues = list(dict.fromkeys(issues))
    return {
        "passed": not issues,
        "issues": issues,
        "session": {
            "id": snapshot.session_id,
            "status": snapshot.status,
            "rounds": snapshot.round_count,
            "elapsed_ms": snapshot.elapsed_ms,
        },
        "experts": {
            expert.value: {
                "artifacts": len(by_expert[expert]),
                "latest_version": getattr(latest.get(expert), "artifact_version", None),
                "llm_calls": getattr(getattr(latest.get(expert), "token_usage", None), "llm_calls", 0),
            }
            for expert in REQUIRED_EXPERTS
        },
        "dispatch": [
            {
                "step": item.step_index,
                "action": _value(item.action),
                "target": _value(item.target_expert),
                "outcome": item.outcome,
            }
            for item in snapshot.dispatch_logs
        ],
        "meal_plan": meal_report,
        "action_plan": action_report,
        "conflicts": {
            "total": len(snapshot.conflicts),
            "unresolved": len(unresolved),
        },
        "tokens": snapshot.total_token_usage.model_dump(),
    }


def run_live_acceptance(
    *,
    start: date | None = None,
    timeout: float = 900.0,
) -> dict[str, Any]:
    credential_source = configure_model_for_probe()
    manager = ModelCallManager()
    if manager.model != "ecnu-max":
        raise ValueError("M2 三专家真实验收要求 OPENAI_MODEL=ecnu-max")
    profile = make_acceptance_profile(start)
    service = EngineService(
        create_real_registry(),
        model_manager=manager,
        runner=InlineRunner(),
        clock=lambda: profile_start(profile),
    )
    started = service.start_chat(profile, eval_mode=True)
    snapshot = service.wait(started.session_id, timeout=timeout)
    report = evaluate_snapshot(snapshot, profile)
    report["model"] = manager.model
    report["credential_source"] = credential_source
    report["randomness_note"] = "temperature=0；模型服务仍可能随版本或并发略有波动"
    return report


def format_report(report: dict[str, Any]) -> str:
    verdict = "PASS" if report.get("passed") else "FAIL"
    session = report.get("session", {})
    meal = report.get("meal_plan", {})
    action = report.get("action_plan", {})
    conflicts = report.get("conflicts", {})
    tokens = report.get("tokens", {})
    experts = report.get("experts", {})
    lines = [
        "M2 三专家真实联调验收",
        f"结论：{verdict}",
        f"模型：{report.get('model')}；调用 {tokens.get('llm_calls', 0)} 次；"
        f"{tokens.get('total_tokens', 0)} tokens；耗时 {session.get('elapsed_ms', 0)} ms",
        f"会话：{session.get('id')} / {session.get('status')} / 轮次 {session.get('rounds')}",
        "专家产物："
        + "；".join(
            f"{name}={row.get('artifacts', 0)} 份/v{row.get('latest_version')}/"
            f"{row.get('llm_calls', 0)} 次模型调用"
            for name, row in experts.items()
        ),
        f"最终餐单：{'已发布' if meal.get('present') else '缺失'} / "
        f"{meal.get('days', 0)} 天 / {meal.get('meals', 0)} 餐",
        f"最终行动：{'已发布' if action.get('present') else '缺失'} / "
        f"{action.get('sessions', 0)} 个环节 / {action.get('covered_days', 0)} 天 / "
        f"{action.get('multi_action_days', 0)} 个多动作日 / "
        f"{len(action.get('unique_exercises', []))} 种动作",
        f"行动模式：{action.get('mode')}；非泳池动作："
        + "、".join(action.get("non_pool_exercises", [])[:8]),
        f"冲突：共 {conflicts.get('total', 0)} 个，未解决 {conflicts.get('unresolved', 0)} 个",
        f"凭据来源：{report.get('credential_source')}（不显示密钥内容）",
    ]
    if report.get("dispatch"):
        lines.append(
            "调度："
            + " -> ".join(
                str(item.get("target") or item.get("action"))
                for item in report["dispatch"]
            )
        )
    if report.get("issues"):
        lines.append("未通过项：")
        lines.extend(f"- {item}" for item in report["issues"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start",
        help="七天窗口首日 YYYY-MM-DD；默认下一个周一",
    )
    parser.add_argument("--timeout", type=float, default=900.0, help="等待会话完成的秒数")
    parser.add_argument("--json", action="store_true", help="仅输出结构化 JSON")
    args = parser.parse_args(argv)
    try:
        start = date.fromisoformat(args.start) if args.start else next_monday()
        report = run_live_acceptance(start=start, timeout=args.timeout)
    except Exception as exc:
        error = {
            "passed": False,
            "status": "error",
            "error_type": type(exc).__name__,
            "error": redact(str(exc)).strip(),
        }
        if args.json:
            print(json.dumps(error, ensure_ascii=False, indent=2))
        else:
            print(
                f"M2 三专家真实联调验收\n结论：ERROR\n"
                f"{type(exc).__name__}: {redact(str(exc)).strip()}",
                file=sys.stderr,
            )
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())