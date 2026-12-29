r"""M1 行动专家独立运行实录：膝伤、组会和睡眠窗口，不读取上游餐单。

运行：在仓库根目录执行 `python -m examples.fitness_schedule_demo`。
只调用真实 FitnessScheduleExpert；产物身份与 Token 用量由 A 的 EngineService 分配。
所有数值是协议测试样例，不构成个人健康建议。
"""

from __future__ import annotations

from datetime import date, timedelta
import json

from agents.fitness_schedule import FitnessScheduleExpert, load_exercise_library
from agents.registry import ExpertRegistry
from core.schemas import (
    BlackboardContext, ExpertId, HealthFlag, ScheduleSlot, UserHealthProfile,
)
from core.service import EngineService, InlineRunner

PLAN_START = "2026-12-14"
MEETING = ScheduleSlot(
    day_of_week="Tue", start_time="19:00", end_time="20:00", label="组会", is_fixed=True,
)


def build_profile() -> UserHealthProfile:
    """M1 约定的独立输入：膝伤 + 固定组会 + 睡眠窗口 + 可用于能量估算的体重。"""
    return UserHealthProfile(
        raw_text=(
            "右膝有旧伤，体重 60 kg；2026 年 12 月 14 日起做七天计划；"
            "每周二 19:00–20:00 有组会；23:00–07:00 睡觉。"
        ),
        plan_start_date=PLAN_START,
        weight_kg=60.0,
        health_flags=[HealthFlag.KNEE_INJURY],
        sleep_window="23:00-07:00",
        fixed_schedule=[MEETING],
    )


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def _overlaps(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
    return a_start < b_end and b_start < a_end


def verify(profile: UserHealthProfile, result) -> dict[str, object]:
    """把 M1 验收口径逐项变成可重复检查，不把未接入的上游写成通过。"""
    artifact = result.structured_artifact
    days = [(date.fromisoformat(PLAN_START) + timedelta(days=i)).isoformat() for i in range(7)]
    banned = {
        item["name"] for item in load_exercise_library()["exercises"]
        if not item.get("knee_safe")
    }
    used = {session.label for session in artifact.exercise_sessions}
    replacements = artifact.replaced_exercises
    meeting_hits = [
        session.start_time for session in artifact.exercise_sessions
        if session.day_of_week == MEETING.day_of_week
        and _overlaps(session.start_time, session.end_time,
                      MEETING.start_time, MEETING.end_time)
    ]
    sleep_guard_hits = [
        f"{session.day_of_week} {session.start_time}"
        for session in artifact.exercise_sessions
        if _overlaps(session.start_time, session.end_time, "21:00", "23:00")
    ]
    sleep_slots = [slot for slot in artifact.weekly_schedule_slots if slot.label == "睡眠"]
    sunday = next(slot for slot in sleep_slots if slot.day_of_week == "Sun")
    energy = round(sum(
        value.estimated_exercise_kcal_per_day
        for value in artifact.daily_totals.values()
        if value.estimated_exercise_kcal_per_day is not None
    ), 1)
    checks = {
        "只点名一位专家": result.expert_id == ExpertId.FITNESS_SCHEDULE,
        "七个工作日键连续": sorted(artifact.daily_totals) == days,
        "排程使用 7×48 半小时格": all(
            _minutes(session.start_time) % 30 == 0
            and _minutes(session.end_time) % 30 == 0
            for session in artifact.exercise_sessions
        ),
        "禁忌动作未入计划": not used & banned,
        "替代动作均带依据": bool(replacements) and all(item.evidence_ids for item in replacements),
        "替代目标未被禁用": all(item.replacement not in banned for item in replacements),
        "与周二组会零重叠": not meeting_hits,
        "睡前两小时无剧烈运动": not sleep_guard_hits,
        "睡眠跨周日到周一": (sunday.start_time, sunday.end_time,
                            sunday.end_day_of_week) == ("23:00", "07:00", "Mon"),
        "每日睡眠 8 小时且达标检查通过": all(
            day.sleep_hours_per_day == 8.0 and day.sleep_guard_passed is True
            for day in artifact.daily_totals.values()
        ),
        "运动消耗按 MET 估算": energy > 0,
        "无上游餐单时总 TDEE 保持 null": all(
            day.total_tdee_kcal is None for day in artifact.daily_totals.values()
        ),
        "缺口写入 uncertainties": any("未提供营养师餐单" in note for note in result.uncertainties)
        and any("未提供餐单和基线消耗" in note for note in result.uncertainties),
        "无需模型调用": result.token_usage.total_tokens == 0
        and result.token_usage.llm_calls == 0,
        "发言区分周累计与日均": (
            "本周累计计划运动消耗" in result.chat_message
            and "平均每日约" in result.chat_message
            and "每日计划运动消耗" not in result.chat_message
        ),
        "发言说明餐时未核对": "未提供餐单，餐时未核对。" in result.chat_message,
        "替代措辞不夸大": (
            "给出替代依据" in result.chat_message
            and "项替代" not in result.chat_message
        ),
        "判断不声称未核对的餐后限制": (
            "餐后限制因未提供餐单未核对" in result.judgments[0].claim
            and "餐后 1 小时" not in result.judgments[0].claim
        ),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise AssertionError("M1 验收未通过：" + "、".join(failed))
    return {
        "checks": checks,
        "exercise_days": [session.day_of_week for session in artifact.exercise_sessions],
        "sessions": [
            f"{item.day_of_week} {item.start_time}-{item.end_time} {item.label} "
            f"{item.exercise_kcal:g} kcal"
            for item in artifact.exercise_sessions
        ],
        "replacements": [
            f"{item.original} -> {item.replacement}（{item.reason}）"
            for item in replacements
        ],
        "planned_exercise_kcal_per_week": energy,
        "uncertainties": result.uncertainties,
    }


def main() -> None:
    profile = build_profile()
    registry = ExpertRegistry()
    registry.register(FitnessScheduleExpert(use_live_loop=False))
    service = EngineService(registry, runner=InlineRunner())

    result = service.run_single_expert("fitness_schedule", profile)
    report = verify(profile, result)
    payload = {
        "input_profile": profile.model_dump(mode="json"),
        "expert_result": result.model_dump(mode="json"),
        "verification": report,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
