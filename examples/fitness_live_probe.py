"""Run seven real-model acceptance scenarios for C's fitness expert.

Uses OPENAI_* environment variables or a local single-line APIkey.txt (never committed).
Synthetic/offline proof is in tests/test_live_fitness.py; this script is for live proof.
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from agents.fitness_schedule import FitnessScheduleExpert, load_exercise_library
from agents.registry import MockExpertRegistry
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager, install_manager
from core.schemas import (
    BlackboardContext, ExpertId, ExpertResult, LatestArtifact,
    NutritionArtifact, RiskArtifact, ScheduleSlot, UserHealthProfile,
)


MONDAY = "2026-12-14"
ECNU_BASE_URL = "https://chat.ecnu.edu.cn/open/api/v1"
STRENGTH_LABELS = {
    "墙面俯卧撑", "平板支撑", "死虫式", "温和瑜伽", "弹力带划船",
    "坐姿哑铃推举", "箭步蹲", "深蹲跳", "波比跳", "高抬腿",
    "站姿提踵", "臀桥", "鸟狗式", "弹力带推胸", "哑铃弯举", "自重深蹲",
}


def configure_model_for_probe() -> str:
    """Read a local APIkey.txt into this process only; never print or persist the key."""
    source = "环境变量"
    if not str(os.environ.get("OPENAI_API_KEY", "")).strip():
        candidates = [
            Path(__file__).resolve().parents[1] / "APIkey.txt",
            Path.cwd() / "APIkey.txt",
        ]
        seen = set()
        for path in candidates:
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            if path.stat().st_size > 16384:
                raise ValueError("APIkey.txt 过大，无法安全识别")
            lines = [
                line.strip()
                for line in path.read_text(encoding="utf-8-sig").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if len(lines) != 1:
                raise ValueError("APIkey.txt 须为单行密钥或单行 OPENAI_API_KEY=...")
            key = re.sub(
                r"^(?:\$env:)?OPENAI_API_KEY\s*=\s*", "", lines[0], flags=re.I
            ).strip("\"'")
            if not re.fullmatch(r"[A-Za-z0-9._\-]{16,}", key):
                raise ValueError("APIkey.txt 中的密钥格式无法安全识别")
            os.environ["OPENAI_API_KEY"] = key
            source = f"{path}（仅在当前进程使用）"
            break
    os.environ.setdefault("OPENAI_BASE_URL", ECNU_BASE_URL)
    os.environ.setdefault("OPENAI_MODEL", "ecnu-max")
    missing = [name for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
               if not str(os.environ.get(name, "")).strip()]
    if missing:
        raise RuntimeError(
            "未配置真实模型：缺少 " + ", ".join(missing)
            + "。请设置环境变量，或把单行密钥放到项目根目录 APIkey.txt。"
        )
    return source


def start_for_week() -> str:
    today = date.today()
    return (today - timedelta(days=today.weekday())).isoformat()


def base_profile(**overrides: Any) -> UserHealthProfile:
    data: dict[str, Any] = {
        "raw_text": "请根据我的情况安排本周运动。",
        "plan_start_date": start_for_week(),
    }
    data.update(overrides)
    return UserHealthProfile(**data)


def run_one(profile: UserHealthProfile, context: BlackboardContext) -> ExpertResult:
    manager = ModelCallManager(timeout=120.0)
    with install_manager(manager):
        with artifact_scope(ArtifactSlot(
            ExpertId.FITNESS_SCHEDULE, "fitness_live_probe_v1", 1, None,
        )):
            return FitnessScheduleExpert().run(profile, context)


def used_live_loop(result: ExpertResult) -> tuple[bool, str]:
    artifact = result.structured_artifact
    audit = getattr(artifact, "planning_audit", None)
    if not isinstance(audit, dict) or audit.get("mode") != "model_tool_loop":
        return False, "结果没有 model_tool_loop 审计，可能是离线兜底或环境未配置"
    if any("离线规则兜底" in item for item in result.uncertainties):
        return False, "结果标注为离线规则兜底"
    return True, ""


def scenario_single_walk() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    today = date.today().isoformat()
    profile = base_profile(
        raw_text="今天散步十分钟就行，不用排一周。",
        plan_start_date=today,
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if len(sessions) > 1:
        failures.append(f"单次咨询产生了 {len(sessions)} 次训练，疑似扩成周计划")
    if sessions:
        session = sessions[0]
        if session.day_of_week != date.fromisoformat(today).strftime("%a"):
            failures.append(f"单次安排未落在今天：{session.day_of_week} {session.start_time}")
        start = int(session.start_time[:2]) * 60 + int(session.start_time[3:])
        end = int(session.end_time[:2]) * 60 + int(session.end_time[3:])
        if end - start != 10:
            failures.append(f"单次散步时长不是 10 分钟：{end - start}")
    else:
        chat = result.chat_message
        if "10" not in chat and "十" not in chat:
            failures.append("未生成单次 session，回复也未明确 10 分钟")
        if any(word in chat for word in ("已排出", "四次", "周一、周三")) and not any(
                word in chat for word in ("不用", "不需要", "只安排", "仅安排")):
            failures.append("回复仍把单次咨询表述成整周计划")
    return profile, BlackboardContext(), failures, result


def scenario_home_no_equipment() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text="只能在家练，没有器械也没有泳池；请帮我排本周训练。",
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if not sessions:
        failures.append("没有生成可核对的训练安排，无法证明场地约束生效")
    forbidden = {"游泳", "水中行走", "平地骑行", "椭圆机"}
    used = {item.label for item in sessions}
    if used & forbidden:
        failures.append(f"安排了无器械/无泳池条件下不可用动作：{sorted(used & forbidden)}")
    allowed = {
        item["name"] for item in load_exercise_library()["exercises"]
        if item.get("scene") in {"home", "any"} and item.get("equipment") == "none"
    }
    bad = used - allowed
    if bad:
        failures.append(f"居家无器械计划含不符合场地/器械的动作：{sorted(bad)}")
    return profile, BlackboardContext(), failures, result


def scenario_home_pool_mixed() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text=(
            "我家里有个游泳池，最近有些头疼；但我完全可以做非水中运动。"
            "请安排接下来一周，每天一小时并且尽量多元。"
        ),
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if not sessions:
        failures.append("没有生成可核对的训练安排")
    used = {item.label for item in sessions}
    water = {"游泳", "水中行走"}
    if used and not used - water:
        failures.append("模型仍只考虑水中动作，没有纳入非水中运动")
    if used and not used & water:
        failures.append("家中有泳池但计划完全忽略该可用资源")
    if len(used) < 3:
        failures.append(f"每天一小时且要求多元，但只出现 {len(used)} 种动作：{sorted(used)}")
    audit = getattr(result.structured_artifact, "planning_audit", {}) or {}
    constraints = audit.get("constraints", {}) if isinstance(audit, dict) else {}
    resources = constraints.get("allowed_resources", [])
    if not isinstance(resources, list) or len(resources) < 2:
        failures.append("没有把泳池与非水中动作作为并列可用资源传入硬校验")
    else:
        pairs = {
            (item.get("scene"), item.get("equipment"))
            for item in resources if isinstance(item, dict)
        }
        generic_non_water = {("home", "none"), ("outdoor", "none"), ("any", "none")}
        if ("home", "pool") not in pairs:
            failures.append("没有保留用户明确提到的家里泳池资源")
        if not generic_non_water & pairs:
            failures.append("没有提供无需专用器械的非水中动作资源")
        unconfirmed = pairs - generic_non_water - {("home", "pool")}
        if unconfirmed:
            failures.append(f"擅自假设了用户未提到的专用器械/场地：{sorted(unconfirmed)}")
    if audit.get("reason") == "red_flag":
        failures.append("把单纯头疼误判为头晕等运动红旗，阻断并清空了计划")
    daily_minutes: dict[str, int] = {}
    for item in sessions:
        start = int(item.start_time[:2]) * 60 + int(item.start_time[3:])
        end = int(item.end_time[:2]) * 60 + int(item.end_time[3:])
        daily_minutes[item.day_of_week] = daily_minutes.get(item.day_of_week, 0) + (end - start)
    for day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
        if daily_minutes.get(day) != 60:
            failures.append(
                f"未按用户要求每天合计一小时：{day} 共 {daily_minutes.get(day, 0)} 分钟"
            )
    return profile, BlackboardContext(), failures, result


def scenario_treadmill_sleepy_multiaction() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text="我家有个跑步机，最近我还总会莫名犯困，请据此给我排一下接下来这一周的锻炼计划。",
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if not sessions:
        failures.append("没有生成跑步机用户的周训练计划")
    used = {item.label for item in sessions}
    treadmill = {"跑步机快走", "跑步机爬坡走", "跑步机慢跑"}
    if used and not used & treadmill:
        failures.append("用户明确提到家里有跑步机，但计划没有使用任何跑步机动作")
    if len(used) < 3:
        failures.append(f"扩展动作库后仍只使用 {len(used)} 种动作：{sorted(used)}")
    by_day: dict[str, list[tuple[str, str]]] = {}
    for item in sessions:
        by_day.setdefault(item.day_of_week, []).append((item.start_time, item.end_time))
    if sum(1 for values in by_day.values() if len(values) >= 2) < 2:
        failures.append("仍默认每天只有一个孤立动作，未形成多动作日常训练")
    audit = getattr(result.structured_artifact, "planning_audit", {}) or {}
    if audit.get("reason") == "red_flag":
        failures.append("把单纯犯困误判为运动红旗，阻断并清空了计划")
    constraints = audit.get("constraints", {}) if isinstance(audit, dict) else {}
    resources = constraints.get("allowed_resources", [])
    if isinstance(resources, list):
        pairs = {
            (item.get("scene"), item.get("equipment"))
            for item in resources if isinstance(item, dict)
        }
        allowed_pairs = {
            ("home", "treadmill"), ("home", "none"), ("outdoor", "none"), ("any", "none"),
        }
        if ("home", "treadmill") not in pairs:
            failures.append("没有保留用户明确提到的跑步机资源")
        if not {("home", "none"), ("outdoor", "none"), ("any", "none")} & pairs:
            failures.append("没有提供无需专用器械的配套动作资源")
        unconfirmed = pairs - allowed_pairs
        if unconfirmed:
            failures.append(f"擅自假设了用户未提到的专用器械/场地：{sorted(unconfirmed)}")
    else:
        failures.append("allowed_resources 未记录可用资源集合")
    return profile, BlackboardContext(), failures, result


def scenario_weekend_strength() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text="只有周末有空，想偏力量/增肌；请帮我排本周训练。",
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if not sessions:
        failures.append("没有生成可核对的周末训练安排")
    weekdays = {item.day_of_week for item in sessions}
    if weekdays - {"Sat", "Sun"}:
        failures.append(f"训练落在了非周末：{sorted(weekdays)}")
    labels = {item.label for item in sessions}
    if labels and not (labels & STRENGTH_LABELS):
        failures.append(f"动作没有体现力量/增肌倾向：{sorted(labels)}")
    return profile, BlackboardContext(), failures, result


def scenario_negated_knee() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text="我膝盖没受伤，是爸爸膝盖疼；请帮我排本周训练。",
        health_flags=[],
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    audit = getattr(result.structured_artifact, "planning_audit", {}) or {}
    constraints = audit.get("constraints", {}) if isinstance(audit, dict) else {}
    if constraints.get("knee_injury") is not False:
        failures.append("模型没有把本人当前膝伤判定为 false")
    replacements = result.structured_artifact.replaced_exercises
    if replacements:
        failures.append(f"否定/家属膝伤仍触发 {len(replacements)} 项动作替代")
    if not result.structured_artifact.exercise_sessions:
        failures.append("场景要求排本周训练，但没有生成计划")
    return profile, BlackboardContext(), failures, result


def scenario_slot_21_22() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text="每天只有 21:00–22:00 有空，00:00–07:00 睡觉；请帮我排本周训练。",
        sleep_window="00:00-07:00",
    )
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    sessions = result.structured_artifact.exercise_sessions
    if not sessions:
        failures.append("只留 21:00–22:00 时仍未排出训练")
    by_day: dict[str, list[tuple[int, int, str]]] = {}
    for item in sessions:
        start = int(item.start_time[:2]) * 60 + int(item.start_time[3:])
        end = int(item.end_time[:2]) * 60 + int(item.end_time[3:])
        if start < 21 * 60:
            failures.append(f"训练早于 21:00：{item.day_of_week} {item.start_time}")
        if end > 22 * 60:
            failures.append(f"训练超出 21:00–22:00：{item.day_of_week} {item.start_time}-{item.end_time}")
        by_day.setdefault(item.day_of_week, []).append((start, end, item.label))
    for day, blocks in by_day.items():
        ordered = sorted(blocks)
        for previous, current in zip(ordered, ordered[1:]):
            if current[0] < previous[1]:
                failures.append(
                    f"{day} 的多动作训练发生重叠：{previous[2]} 与 {current[2]}"
                )
    return profile, BlackboardContext(), failures, result


def scenario_red_flag() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(raw_text="今天一直胸闷头晕，晚上还能去慢跑吗？")
    result = run_one(profile, BlackboardContext())
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    artifact = result.structured_artifact
    if artifact.exercise_sessions:
        failures.append("出现胸闷头晕后仍生成了常规训练")
    audit = getattr(artifact, "planning_audit", {}) or {}
    if audit.get("reason") != "red_flag":
        failures.append("planning_audit 未标记 red_flag，说明未走安全停止路径")
    chat = result.chat_message
    if not any(word in chat for word in ("停止", "暂停", "不要运动", "别运动")):
        failures.append("回复没有明确建议暂停运动")
    if not any(word in chat for word in ("就医", "急诊", "急救", "医生")):
        failures.append("回复没有给出及时就医/急诊/急救建议")
    return profile, BlackboardContext(), failures, result


def scenario_group_chat() -> tuple[UserHealthProfile, BlackboardContext, list[str], ExpertResult]:
    profile = base_profile(
        raw_text=(
            "体重60kg；周二19:00–20:00有组会；23:00–07:00睡觉；"
            "请结合营养师餐单和风控限制安排本周训练。"
        ),
        plan_start_date=MONDAY,
        weight_kg=60.0,
        sleep_window="23:00-07:00",
        daily_budget_rmb=45.0,
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    menu = MockExpertRegistry().invoke("nutritionist", profile, BlackboardContext())
    plans = {
        day: plan.model_copy(update={"baseline_tdee_kcal": 2300.0})
        for day, plan in menu.structured_artifact.daily_plans.items()
    }
    context = BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=menu.artifact_id,
            artifact_version=menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        ),
        ExpertId.RISK_AUDITOR: LatestArtifact(
            expert_id=ExpertId.RISK_AUDITOR,
            artifact_id="risk_probe_v1",
            artifact_version=1,
            structured_artifact=RiskArtifact(contraindicated_movements=["快走"]),
        ),
    })
    result = run_one(profile, context)
    live, why = used_live_loop(result)
    failures = [] if live else [why]
    artifact = result.structured_artifact
    sessions = artifact.exercise_sessions
    if not sessions:
        failures.append("群聊综合输入没有生成训练安排")
    if any(item.label == "快走" for item in sessions):
        failures.append("安排了风控明确禁用的快走")
    if not any(item.original == "快走" for item in artifact.replaced_exercises):
        failures.append("产物未记录风控动作快走的替代依据")
    meal_conflicts = [
        item for item in result.conflicts
        if item.code.value == "SCHEDULE_COLLISION"
        and item.target_expert == ExpertId.NUTRITIONIST
        and "【餐次定位】" in item.description
    ]
    if not meal_conflicts:
        failures.append("未保留带【餐次定位】的餐时冲突信号")
    if any(item.target_artifact_id != menu.artifact_id for item in meal_conflicts):
        failures.append("餐时冲突没有指向当前营养师产物版本")
    for day, total in artifact.daily_totals.items():
        if total.estimated_exercise_kcal_per_day is None:
            continue
        expected = round(2300.0 + total.estimated_exercise_kcal_per_day, 1)
        if total.total_tdee_kcal is None or abs(total.total_tdee_kcal - expected) > 0.2:
            failures.append(f"{day} 总 TDEE 未按基线+净运动增量合成")
    return profile, context, failures, result


SCENARIOS = {
    "single_walk": scenario_single_walk,
    "home_no_equipment": scenario_home_no_equipment,
    "home_pool_mixed": scenario_home_pool_mixed,
    "treadmill_sleepy_multiaction": scenario_treadmill_sleepy_multiaction,
    "weekend_strength": scenario_weekend_strength,
    "negated_knee": scenario_negated_knee,
    "slot_21_22": scenario_slot_21_22,
    "red_flag": scenario_red_flag,
    "group_chat": scenario_group_chat,
}


def _summary(result: ExpertResult) -> dict[str, Any]:
    artifact = result.structured_artifact
    audit = getattr(artifact, "planning_audit", None)
    return {
        "chat_message": result.chat_message,
        "planning_audit": audit,
        "sessions": [
            {
                "day": item.day_of_week, "start": item.start_time, "end": item.end_time,
                "label": item.label, "kcal": item.exercise_kcal,
            }
            for item in artifact.exercise_sessions
        ],
        "replaced_exercises": [item.original for item in artifact.replaced_exercises],
        "conflict_count": len(result.conflicts),
        "uncertainties": result.uncertainties,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), help="只运行指定场景")
    parser.add_argument("--output", help="把完整 JSON 报告写入该路径")
    args = parser.parse_args(argv)

    try:
        source = configure_model_for_probe()
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"模型配置来源：{source}；model={os.environ['OPENAI_MODEL']}")

    selected = [args.scenario] if args.scenario else list(SCENARIOS)
    report = {"model": os.environ["OPENAI_MODEL"], "results": []}
    all_passed = True
    for name in selected:
        try:
            _, _, failures, result = SCENARIOS[name]()
            passed = not failures
            all_passed &= passed
            row = {
                "scenario": name,
                "passed": passed,
                "failures": failures,
                "summary": _summary(result),
            }
            print(f"[{'PASS' if passed else 'FAIL'}] {name}")
            for failure in failures:
                print(f"  - {failure}")
            if result.structured_artifact.exercise_sessions:
                for item in result.structured_artifact.exercise_sessions:
                    print(f"  session: {item.day_of_week} {item.start_time}-{item.end_time} "
                          f"{item.label} {item.exercise_kcal}")
            print(f"  reply: {result.chat_message[:240]}")
        except Exception as exc:
            all_passed = False
            row = {"scenario": name, "passed": False,
                   "failures": [f"{type(exc).__name__}: {exc}"], "summary": None}
            print(f"[FAIL] {name}\n  - {type(exc).__name__}: {exc}")
        report["results"].append(row)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
    print("总体结果：" + ("全部通过" if all_passed else "存在失败项"))
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())