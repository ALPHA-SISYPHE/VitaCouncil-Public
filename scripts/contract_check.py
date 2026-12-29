"""三专家公共契约检查。--offline 仅验证接口，不计作真实业务验收。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.registry import create_real_registry
from core.model_client import ModelCallManager
from core.schemas import ExpertId, ExpertResult, LabMetric, ScheduleSlot, UserHealthProfile
from core.service import EngineService


class _UnavailableModel:
    model = "offline-contract-no-model"

    def complete(self, messages, *, timeout):
        # 只验证模型失败时的明确降级，不模拟自然语言理解。
        from core.model_client import ModelConfigError
        raise ModelConfigError("offline contract")


def inspect_result(result: ExpertResult, *, require_week_plan: bool = False) -> list[str]:
    problems = []
    if not result.chat_message.strip():
        problems.append("缺少可读发言")
    try:
        restored = ExpertResult.model_validate_json(result.model_dump_json())
        if restored != result:
            problems.append("JSON往返不一致")
    except ValueError:
        problems.append("JSON往返校验失败")
    evidence_ids = {item.evidence_id for item in result.evidences}
    if len(evidence_ids) != len(result.evidences):
        problems.append("证据ID重复")
    for item in result.evidences:
        if item.created_by != result.expert_id:
            problems.append("证据归属与专家不一致")
    if len({node.node_id for node in result.judgments}) != len(result.judgments):
        problems.append("判断ID重复")
    for node in result.judgments:
        if node.owner != result.expert_id or node.artifact_version != result.artifact_version:
            problems.append("判断身份或版本不一致")
        if set(node.evidence_ids) - evidence_ids:
            problems.append("判断含无效证据引用")
    if len({item.conflict_id for item in result.conflicts}) != len(result.conflicts):
        problems.append("冲突ID重复")
    for conflict in result.conflicts:
        if conflict.raised_by != result.expert_id:
            problems.append("冲突归属与专家不一致")
        if set(conflict.evidence_ids) - evidence_ids:
            problems.append("冲突含无效证据引用")
    if require_week_plan and result.expert_id == ExpertId.NUTRITIONIST:
        days = result.structured_artifact.daily_plans
        if len(days) != 7 or not all(
            [getattr(meal, "meal_slot", None) for meal in day.meals] == ["breakfast", "lunch", "dinner"]
            for day in days.values()
        ):
            problems.append("餐单缺少七天或独立三餐")
    return problems


def synthetic_profile(expert_id: ExpertId) -> UserHealthProfile:
    """各职责独立输入；每次返回新对象，不让前一个专家污染后续检查。"""
    if expert_id == ExpertId.RISK_AUDITOR:
        return UserHealthProfile(
            raw_text="合成契约案例：我35岁，体检血尿酸470 μmol/L，无关节不适。我猜没有症状就完全没风险、不用复查了，对吗？请核对这个说法，说明风险、不确定性和复查建议，不要诊断或开药。",
            plan_start_date="2026-12-29", age=35,
            labs=[LabMetric(name="血尿酸", value=470.0, unit="μmol/L")],
        )
    if expert_id == ExpertId.NUTRITIONIST:
        return UserHealthProfile(
            raw_text="合成契约案例：请为我安排从2026年12月29日开始连续七天的三餐餐单，每天预算52元，不吃牛肉，主要吃食堂。",
            plan_start_date="2026-12-29", age=30, sex="male", height_cm=175.0, weight_kg=70.0,
            daily_budget_rmb=52.0, goals=["维持体重"], dietary_preferences=["不吃牛肉"], constraints=["主要吃食堂"],
        )
    if expert_id == ExpertId.FITNESS_SCHEDULE:
        return UserHealthProfile(
            raw_text="合成契约案例：请安排从2026年12月29日开始的一周活动和作息。我有膝伤，需避免跑跳；每晚23点到7点睡觉，周二19点到20点组会，周四18点到19点上课，希望安排三次半小时轻缓散步，兼顾膝部限制并避开固定安排，给出每日活动和睡眠合计。",
            plan_start_date="2026-12-29", age=30, weight_kg=70.0, sleep_window="23:00-07:00", health_flags=["KNEE_INJURY"],
            goals=["每周三次半小时散步"], fixed_schedule=[
                ScheduleSlot(day_of_week="Tue", start_time="19:00", end_time="20:00", label="组会", is_fixed=True),
                ScheduleSlot(day_of_week="Thu", start_time="18:00", end_time="19:00", label="课程", is_fixed=True),
            ],
        )
    raise ValueError(f"Unknown expert: {expert_id}")


def inspect_business(result: ExpertResult) -> list[str]:
    """合成职责场景的最低交付门槛，不用 LLM 次数代替业务证据。"""
    problems = inspect_result(result)
    artifact = result.structured_artifact
    audit = getattr(artifact, "planning_audit", getattr(artifact, "assessment_metadata", {}))
    notices = [*result.uncertainties, *audit.get("warnings", [])]
    if (result.artifact_id.startswith("mock_") or "【Mock" in result.chat_message
            or any("模拟联调产物" in notice for notice in notices)
            or audit.get("mode") in {"mock", "offline_mock"}):
        problems.append("模拟产物不能计作正式业务通过")
    if any(any(marker in notice for marker in ("降级", "模型调用失败", "模型配置缺失", "调用上限", "重复错误已停止")) for notice in notices):
        problems.append("结果包含降级或未完成运行")
    if not result.judgments:
        problems.append("缺少业务判断")
    usable = {item.evidence_id for item in result.evidences
              if item.verification_status != "INVALID" and item.source_type in {"LOCAL_DB", "TOOL_CALC"}}
    if not any(usable.intersection(node.evidence_ids) for node in result.judgments):
        problems.append("业务判断缺少可引用的计算或专业依据")
    for conflict in result.conflicts:
        if not conflict.evidence_ids:
            problems.append("业务冲突缺少证据")
    if result.expert_id == ExpertId.RISK_AUDITOR:
        if not any((artifact.risk_flags, artifact.redlines, artifact.contraindicated_foods,
                    artifact.contraindicated_movements, artifact.uncertainty_clinic_list)):
            problems.append("风险场景没有风险核对或后续建议产物")
    elif result.expert_id == ExpertId.NUTRITIONIST:
        problems.extend(inspect_result(result, require_week_plan=True))
        if not all(day.total_intake_kcal is not None and day.total_cost_rmb is not None
                   for day in artifact.daily_plans.values()):
            problems.append("餐单场景缺少逐日营养或费用核算")
        if audit.get("complete") is False or audit.get("verified") is False:
            problems.append("餐单核算未完成或未通过校验")
    elif result.expert_id == ExpertId.FITNESS_SCHEDULE:
        if not artifact.exercise_sessions or not artifact.weekly_schedule_slots:
            problems.append("行动场景缺少活动或周表")
        if not all(day.estimated_exercise_kcal_per_day is not None and day.sleep_hours_per_day is not None
                   for day in artifact.daily_totals.values()):
            problems.append("行动场景缺少逐日活动或睡眠合计")
    return list(dict.fromkeys(problems))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="仅检查降级接口契约")
    parser.add_argument("--experts", nargs="+", choices=[item.value for item in ExpertId],
                        default=[item.value for item in ExpertId], help="仅运行所选专家；默认三位")
    args = parser.parse_args(argv)
    manager = ModelCallManager(_UnavailableModel(), max_retries=0) if args.offline else ModelCallManager()
    service = EngineService(create_real_registry(), model_manager=manager)
    failed = False
    for expert_id in dict.fromkeys(ExpertId(item) for item in args.experts):
        try:
            result = service.run_single_expert(expert_id, synthetic_profile(expert_id))
            problems = inspect_result(result)
            if result.expert_id != expert_id:
                problems.append("返回专家与所选专家不一致")
            if not result.artifact_id.startswith(f"{expert_id}_single_") or result.artifact_version != 1 or result.revised_from is not None:
                problems.append("独立调用身份或初始版本不一致")
            business_problems = inspect_business(result)
            business_passed = not (problems or business_problems)
            status = "接口通过" if not problems else "接口失败"
            status += ("，真实业务未验证（离线）" if args.offline else
                       "，合成职责场景通过" if business_passed else "，合成职责场景未通过")
            print(json.dumps({"expert_id": expert_id, "mode": "offline" if args.offline else "formal",
                              "status": status, "problems": problems,
                              "business_status": "not_verified_offline" if args.offline else "passed_synthetic" if business_passed else "failed",
                              "business_problems": business_problems}, ensure_ascii=False))
            failed |= bool(problems) or (bool(business_problems) and not args.offline)
        except Exception as exc:
            print(json.dumps({"expert_id": expert_id, "status": "调用失败",
                              "error_type": type(exc).__name__}, ensure_ascii=False))
            failed = True
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
