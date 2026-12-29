"""成员B本机单兵体验入口，默认不将人工健康输入写入文件。"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

from agents.registry import ExpertRegistry
from agents.medical_scope import role_introduction
from core.model_client import MODEL_ENV, ModelCallManager, ModelConfig, ModelConfigError
from core.schemas import ExpertResult, NutritionArtifact, RiskArtifact, UserHealthProfile
from core.service import EngineService, InlineRunner
from tools.nutrition_tools import load_foods

CHAT_ECNU_BASE_URL = "https://chat.ecnu.edu.cn/open/api/v1"
DEFAULT_MODEL = "ecnu-max"
EXPERTS = {"1": "risk_auditor", "2": "nutritionist", "风控": "risk_auditor", "营养": "nutritionist"}
LABELS = {"risk_auditor": "风控专家", "nutritionist": "营养专家"}


class OfflineManager(ModelCallManager):
    """显式离线模式在A的模型调用入口前停止，不创建另一套客户端。"""

    def call(self, messages, *, max_retries=None):
        raise ModelConfigError("已选择离线规则模式")


@dataclass
class CaseRun:
    result: ExpertResult
    mode: str
    model: str
    elapsed_seconds: float
    successful_requests: int
    call_records: list[dict]


def configuration_message() -> str:
    try:
        ModelConfig.from_env()
    except ModelConfigError:
        missing = [name for name in MODEL_ENV if not os.environ.get(name, "").strip()]
        reason = "缺少 " + "、".join(missing) if missing else "模型配置格式无效"
        return reason + "。可用 /configure 在本机隐藏输入密钥，或在当前终端配置 OPENAI_* 环境变量。"
    return "模型咨询配置已就绪。仍需以本次请求和业务核验结果为准。"


def configure(*, input_fn: Callable = input, output_fn: Callable = print,
              secret_fn: Callable | None = None) -> bool:
    """密钥只进入当前进程环境，拒绝getpass在非终端时退化为明文输入。"""
    if secret_fn is None:
        if not sys.stdin.isatty():
            output_fn("请在本机交互终端使用 /configure，当前输入通道无法保证隐藏密钥。")
            return False
        secret_fn = getpass.getpass
    base = input_fn(f"服务基址，回车使用 {CHAT_ECNU_BASE_URL}\n> ").strip() or CHAT_ECNU_BASE_URL
    default_model = os.environ.get("OPENAI_MODEL", "").strip() or DEFAULT_MODEL
    model = input_fn(f"模型名，回车使用 {default_model}\n> ").strip() or default_model
    key = secret_fn("请输入 API 密钥，输入不可见，回车提交\n> ").strip()
    if not key:
        output_fn("未输入密钥，配置未更改。")
        return False
    values = dict(OPENAI_API_KEY=key, OPENAI_BASE_URL=base, OPENAI_MODEL=model)
    try:
        ModelConfig.from_env(values)
    except ModelConfigError:
        output_fn("服务基址或模型配置无效，配置未更改。")
        return False
    os.environ.update(values)
    output_fn("模型配置已在当前进程生效。密钥不回显、不写文件，退出进程后失效。")
    return True


def semantic_status(result: ExpertResult) -> str:
    artifact = result.structured_artifact
    metadata = (getattr(artifact, "assessment_metadata", {}) if isinstance(artifact, RiskArtifact)
                else getattr(artifact, "planning_audit", {}))
    status = metadata.get("semantic_status")
    if status in ("complete", "incomplete", "unavailable", "not_applicable"):
        return status
    return "incomplete" if any("降级" in note for note in result.uncertainties) else "complete"


def run_case(expert_id: str, raw_text: str, *, offline: bool = False,
             manager: ModelCallManager | None = None, today: date | None = None,
             model_label: str | None = None) -> CaseRun:
    """每次创建独立服务和画像，只注册被点名的专家，不保存人工输入。"""
    if expert_id == "risk_auditor":
        from agents.risk_auditor import RiskAuditor
        expert = RiskAuditor()
    elif expert_id == "nutritionist":
        from agents.nutritionist import Nutritionist
        expert = Nutritionist()
    else:
        raise ValueError("请选择风控或营养专家")
    injected = manager is not None
    manager = manager or (OfflineManager() if offline else ModelCallManager())
    registry = ExpertRegistry()
    registry.register(expert)
    day = today or date.today()
    service = EngineService(registry, model_manager=manager, runner=InlineRunner(), clock=lambda: day)
    started = time.perf_counter()
    # The model decides the requested planning window. The host supplies the local
    # start date and does not parse calendar-language keywords.
    start_date = day.isoformat()
    result = service.run_single_expert(expert_id, UserHealthProfile(raw_text=raw_text,
                                                                    plan_start_date=start_date))
    elapsed = time.perf_counter() - started
    scope = result.artifact_id[len(expert_id) + 1:].rsplit("_v", 1)[0]
    calls = manager.records(scope)
    successful = sum(record.ok for record in calls)
    if offline:
        mode = "离线规则，语义能力降级"
    elif injected:
        mode = "测试替身，仅核验交互和确定性业务"
    elif not successful:
        mode = "降级结果，真实模型未成功返回"
    elif semantic_status(result) == "not_applicable":
        mode = "真实模型已响应，本次仅说明职责范围"
    elif semantic_status(result) != "complete":
        mode = "真实模型已响应，语义核验不完整，结果降级"
    else:
        mode = "真实模型已响应，业务结果仍需按条件复核"
    return CaseRun(result, mode, model_label or (calls[0].model if calls else "未调用"),
                   elapsed, successful, [dict(model=c.model, ok=c.ok, attempt=c.attempt,
                                              prompt_tokens=c.prompt_tokens,
                                              completion_tokens=c.completion_tokens,
                                              latency_ms=c.latency_ms, error=c.error) for c in calls])


def _value(value, unit="") -> str:
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "通过" if value else "未通过"
    return f"{value:g}{unit}" if isinstance(value, (int, float)) else str(value)


def _items(title: str, items: list[str], output_fn: Callable):
    output_fn(title)
    for item in items:
        output_fn("  - " + item)
    if not items:
        output_fn("  暂无已列项目，需结合不确定性查看。")


_SCENE_LABELS = {
    "home": "居家",
    "canteen": "食堂",
    "takeaway": "外卖",
    "convenience": "便利店",
    "external_meal": "外食（未核算）",
}


def _friendly_food_name(name: str) -> str:
    """将资料库全称压缩为用户可读名称，底层 food_id 与克数不变。"""
    value = str(name).strip()
    if "普通豆腐" in value:
        return "普通豆腐"
    value = value.replace("硫酸钙凝固", "").strip()
    return value or str(name)


def _format_grams(value: object) -> str:
    if isinstance(value, (int, float)):
        return f"{value:g}g"
    return str(value)


def _meal_food_lines(meal) -> list[str]:
    foods = load_foods()
    lines: list[str] = []
    for item in getattr(meal, "components", []) or []:
        if not isinstance(item, dict):
            continue
        food = foods.get(item.get("food_id"), {})
        name = _friendly_food_name(food.get("name", item.get("food_id", "食材")))
        lines.append(f"{name} {_format_grams(item.get('grams'))}")
    if lines:
        return lines
    # 兼容旧产物或第三方构造的 Meal。仅去掉场景标题，不改动审计字段。
    return [str(item) for item in (getattr(meal, "foods", []) or [])[1:]]


def _friendly_meal_title(meal) -> str:
    foods = list(getattr(meal, "foods", []) or [])
    if not foods:
        return ""
    title = str(foods[0])
    for source, target in _SCENE_LABELS.items():
        title = title.replace(f"（{source}）", "").replace(f"({source})", "")
    title = title.replace("硫酸钙凝固普通豆腐", "普通豆腐").replace("硫酸钙凝固", "")
    return title.strip(" ｜")


def _render_plan_days(day_mapping: dict, output_fn: Callable,
                      *, title: str = "七天餐单明细",
                      uncertainties: list[str] | None = None,
                      answer: str = "") -> None:
    days = sorted(day_mapping.items())
    delivered = [(key, day) for key, day in days if day.meals]
    if not delivered:
        output_fn("当前尚未交付餐单。")
        return
    output_fn(f"\n{title}（份量按食材重量估算，生食材请按说明熟制）")
    labels = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}
    for day_key, day in delivered:
        output_fn("")
        output_fn(day_key)
        for meal in day.meals:
            slot = labels.get(meal.meal_slot, meal.meal_slot)
            scene = _SCENE_LABELS.get(getattr(meal, "scene", None), getattr(meal, "scene", ""))
            scene_text = f"｜{scene}" if scene else ""
            meal_title = _friendly_meal_title(meal)
            dish_text = f"｜{meal_title}" if meal_title else ""
            output_fn(f"  {slot} {meal.start_time}–{meal.end_time}{scene_text}{dish_text}｜"
                      f"{_value(meal.meal_kcal, ' kcal')}｜{_value(meal.cost_rmb, ' 元')}")
            for ingredient in _meal_food_lines(meal):
                output_fn("    - " + ingredient)
        macros = getattr(day, "macros_g", None) or {}
        protein = macros.get("protein_g")
        output_fn(f"  每日合计：{_value(day.total_cost_rmb, ' 元')}｜"
                  f"热量 {_value(day.total_intake_kcal, ' kcal')}｜蛋白质 {_value(protein, ' g')}｜"
                  f"预算状态 {_value(day.budget_passed)}")
    missing = [key for key, day in days if not day.meals]
    if missing:
        output_fn("尚未交付：" + "、".join(missing))
    output_fn("价格为资料支持的场景估价，实际供给与当地价格请再确认。")
    notices = _user_facing_nutrition_notices(uncertainties or [], answer)
    if notices:
        output_fn("需要留意：")
        for item in notices:
            output_fn("  - " + item)


def _render_weekly_plan(artifact: NutritionArtifact, output_fn: Callable,
                        *, title: str = "七天餐单明细",
                        uncertainties: list[str] | None = None,
                        answer: str = "", focus_revision: bool = False) -> None:
    revision_line = _revision_summary(artifact)
    if revision_line:
        output_fn(revision_line)
    source = uncertainties if uncertainties is not None else getattr(artifact, "nutrition_uncertainties", [])
    diff = (getattr(artifact, "planning_audit", {}) or {}).get("revision_diff", {})
    changed = diff.get("changed_dates", [])
    day_mapping = ({key: value for key, value in artifact.daily_plans.items() if key in changed}
                   if focus_revision and changed else artifact.daily_plans)
    _render_plan_days(day_mapping, output_fn, title="本次调整后的日期" if focus_revision and changed else title,
                      uncertainties=source, answer=answer)


def _revision_summary(artifact: NutritionArtifact, date_filter: str | None = None) -> str:
    """只从已核验的修订差异说明本次实际变更，失败项明确保留旧方案。"""
    audit = getattr(artifact, "planning_audit", {}) or {}
    diff = audit.get("revision_diff", {}) if isinstance(audit, dict) else {}
    if not isinstance(diff, dict):
        return ""
    slot_labels = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}
    meals = [item for item in diff.get("changed_meals", [])
             if isinstance(item, dict) and (date_filter is None or item.get("date") == date_filter)]
    rejected = [key for key in (diff.get("rejected_dates", {}) or {})
                if date_filter is None or key == date_filter]
    if meals:
        labels = []
        for item in meals:
            label = str(item.get("date", ""))
            slot = slot_labels.get(item.get("meal_slot"), item.get("meal_slot"))
            label = f"{label}{slot}" if slot else label
            if label and label not in labels:
                labels.append(label)
        return "本次实际调整：" + "、".join(labels) + "。"
    if rejected:
        return "以下日期未能完成调整，原方案保留：" + "、".join(rejected) + "。"
    return ""


_INTERNAL_NOTICE = re.compile(
    r"模型|语义核验|解析器|结构化字段|未被模型|token|http|schema|prompt|"
    r"工具调用|函数调用|内部标签|拒绝\s*\d+项|漏提\s*\d+项",
    re.I,
)


def _notice_key(value: str) -> str:
    return re.sub(r"[\s，。；、：:（）()]+", "", value).casefold()


def _user_facing_nutrition_notices(values: list[str], answer: str = "") -> list[str]:
    """合并重复的营养缺口提示，默认输出过滤内部解析和审计措辞。"""
    answer_key = _notice_key(answer)
    unique: list[str] = []
    keys: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        notice = value.strip()
        key = _notice_key(notice)
        if not key or _INTERNAL_NOTICE.search(notice):
            continue
        if answer_key and (key in answer_key or answer_key in key):
            continue
        if any(key == prior or key in prior or prior in key for prior in keys):
            continue
        unique.append(notice)
        keys.append(key)
    return unique


def render(run: CaseRun, output_fn: Callable = print) -> None:
    result = run.result
    # 默认输出面向用户，不暴露解析状态、内部降级标签或模型运行摘要。
    # 用户仍可用 /details 与 /json 查看完整审计信息。
    if run.mode.startswith("离线"):
        output_fn("（离线参考）")
    elif run.mode.startswith("降级结果"):
        output_fn("（模型暂不可用，以下仅为有限规则整理的参考）")
    output_fn(f"\n{LABELS[result.expert_id]}：{result.chat_message}")
    artifact = result.structured_artifact
    metadata = (getattr(artifact, "assessment_metadata", {}) if isinstance(artifact, RiskArtifact)
                else getattr(artifact, "planning_audit", {}))
    scope_only = metadata.get("input_scope") in ("out_of_scope", "role_introduction")
    if scope_only:
        return
    if isinstance(artifact, RiskArtifact):
        # 确保具体安全提醒可见，同时避免把机器枚举和整份审计清单铺给用户。
        for alert in dict.fromkeys(artifact.redlines):
            if alert and alert not in result.chat_message:
                output_fn("安全提醒：" + alert)
        # 缺失信息与解析器审计原文保留在完整产物和 /json 中。
        # 默认界面只显示专家已经组织成自然语言的追问，避免把内部标签直接交给用户。
    elif isinstance(artifact, NutritionArtifact):
        if any(day.meals for day in artifact.daily_plans.values()):
            _render_weekly_plan(artifact, output_fn, title="餐单明细",
                                uncertainties=result.uncertainties, answer=result.chat_message)


def render_details(run: CaseRun, output_fn: Callable = print):
    output_fn("详细依据与计算记录")
    for item in run.result.evidences:
        output_fn(f"{item.evidence_id}  {item.source_type}  {item.verification_status}")
        output_fn(item.source_ref)
        output_fn(item.snippet)
    artifact = run.result.structured_artifact.model_dump(mode="json")
    details = {key: artifact[key] for key in (
        "assessment_metadata", "planning_audit", "data_versions", "calculation_note", "price_note") if key in artifact}
    details["call_records"] = run.call_records
    output_fn(json.dumps(details, ensure_ascii=False, indent=2))
    if "daily_plans" in artifact:
        output_fn("逐餐食材、份量和质量核验")
        output_fn(json.dumps(artifact["daily_plans"], ensure_ascii=False, indent=2))


def task_main(argv=None, *, input_fn: Callable = input, output_fn: Callable = print) -> int:
    parser = argparse.ArgumentParser(description="双专家独立交互测试，不保存人工健康输入。")
    parser.add_argument("--offline", action="store_true", help="显式只运行离线规则")
    parser.add_argument("--configure", action="store_true", help="在本机隐藏输入当前进程密钥")
    args = parser.parse_args(argv)
    offline, expert_id, latest = args.offline, None, None
    output_fn("VitaCouncil 双专家单兵测试\n人工输入默认不保存，每次新需求独立调用。")
    output_fn("真实模型模式会将本次需求发送到所配置服务，离线模式在本机运行。")
    try:
        if args.configure:
            configure(input_fn=input_fn, output_fn=output_fn)
        output_fn("已选择离线规则模式。" if offline else configuration_message())
        while True:
            prompt = ("选择 1 风控 / 2 营养 / q 退出\n> " if expert_id is None else
                      f"{LABELS[expert_id]}，输入需求或 /switch、/configure、/offline、/model、/quit\n> ")
            raw = input_fn(prompt).strip()
            if not raw:
                continue
            if raw.lower() in ("q", "quit", "exit", "/quit"):
                break
            if raw == "/switch":
                expert_id, latest = None, None
                continue
            if raw == "/configure":
                if configure(input_fn=input_fn, output_fn=output_fn):
                    offline = False
                continue
            if raw == "/offline":
                offline = True
                output_fn("已选择离线规则模式。")
                continue
            if raw == "/model":
                offline = False
                output_fn(configuration_message())
                continue
            if raw in ("/json", "/details"):
                if latest is None:
                    output_fn("尚无本次结果。")
                elif raw == "/json":
                    output_fn("完整 JSON，仅显示在当前终端。")
                    output_fn(latest.result.model_dump_json(indent=2))
                else:
                    render_details(latest, output_fn)
                continue
            if expert_id is None:
                expert_id = EXPERTS.get(raw)
                if expert_id is None:
                    output_fn("请输入 1 或 2 选择专家。")
                else:
                    output_fn(role_introduction(expert_id))
                continue
            if raw.startswith("/"):
                output_fn("未知命令，可用 /switch、/json、/details、/configure、/offline、/model、/quit。")
                continue
            try:
                latest = None
                latest = run_case(expert_id, raw, offline=offline)
                render(latest, output_fn)
            except Exception as exc:
                output_fn(f"本次测试未完成（{type(exc).__name__}），可重试、切换专家或退出。")
                output_fn("请核对配置与资料，不输出底层异常正文。")
    except (EOFError, KeyboardInterrupt):
        pass
    output_fn("已退出，人工健康输入未写入文件。")
    return 0


HELP = """/help 操作说明   /switch 切换专家   /new 当前专家新对话
/profile 当前有效画像与待核实项   /details 依据、工具与计算
/json 本轮完整结果   /usage 本轮与会话用量
/plan 完整方案；/plan YYYY-MM-DD 查看某天份量
/debug 调试开关   /retry 重试失败请求
/offline 离线规则   /model 模型咨询   /configure 本机配置   /quit 退出"""


def render_dialogue(reply, output_fn: Callable = print, *, debug: bool = False,
                    announced_alerts: list[str] | None = None) -> None:
    answer = reply.answer
    for alert in announced_alerts or []:
        answer = answer.replace(alert, "").strip()
    output_fn(f"\n{LABELS[reply.expert_id]}：{answer}")
    for alert in dict.fromkeys(reply.safety_alerts):
        if alert not in reply.answer and alert not in (announced_alerts or []):
            output_fn("安全提醒：" + alert)
    if reply.result is not None and isinstance(reply.result.structured_artifact, NutritionArtifact):
        artifact = reply.result.structured_artifact
        if any(day.meals for day in artifact.daily_plans.values()):
            complete = len(artifact.daily_plans) == 7 and all(len(day.meals) == 3 for day in artifact.daily_plans.values())
            _render_weekly_plan(artifact, output_fn,
                                title="七天餐单明细" if complete else "餐单明细（当前已交付部分）",
                                uncertainties=reply.result.uncertainties, answer=reply.answer,
                                focus_revision=True)
    if debug:
        output_fn(json.dumps(reply.as_dict(), ensure_ascii=False, indent=2))


def main(argv=None, *, input_fn: Callable = input, output_fn: Callable = print,
         service_factory=None) -> int:
    """默认连续咨询；--task 保留原有每次独立的正式任务抽测入口。"""
    from agents.conversation.dialogue import ConsultationService
    if not os.environ.get("OPENAI_MODEL", "").strip():
        os.environ["OPENAI_MODEL"] = DEFAULT_MODEL
    parser = argparse.ArgumentParser(description="VitaCouncil 双专家连续咨询，默认仅内存保存当前会话；未设置 OPENAI_MODEL 时使用 ecnu-max。")
    parser.add_argument("--offline", action="store_true", help="显式选择有限离线规则")
    parser.add_argument("--configure", action="store_true", help="本机隐藏输入学校模型配置")
    parser.add_argument("--task", action="store_true", help="独立任务抽测，每条需求全新上下文")
    args = parser.parse_args(argv)
    if args.task:
        task_args = (["--offline"] if args.offline else []) + (["--configure"] if args.configure else [])
        return task_main(task_args, input_fn=input_fn, output_fn=output_fn)
    service = (service_factory or ConsultationService)()
    offline, debug, expert_id = args.offline, False, None
    class _ModelLogFilter(logging.Filter):
        def filter(self, record):
            return debug
    log_filter = _ModelLogFilter()
    model_logger = logging.getLogger("core.model_client")
    model_logger.addFilter(log_filter)
    output_fn("VitaCouncil 双专家连续咨询\n会话不保存到文件，退出即清除。用 /help 查看操作。")
    output_fn("模型咨询会将当前资料发送到已配置服务；可主动选择 /offline。")
    try:
        if args.configure:
            configure(input_fn=input_fn, output_fn=output_fn)
        if offline:
            output_fn("已选择离线规则模式。")
        else:
            try:
                ModelConfig.from_env()
            except ModelConfigError:
                output_fn(configuration_message())
        while True:
            prompt = "选择 1 风控 / 2 营养 / q 退出\n> " if expert_id is None else "你："
            raw = input_fn(prompt).strip()
            if not raw:
                continue
            if raw.lower() in {"q", "quit", "exit", "/quit"}:
                break
            if raw == "/help":
                output_fn(HELP)
                continue
            if raw == "/switch":
                expert_id = None
                continue
            if raw == "/configure":
                if configure(input_fn=input_fn, output_fn=output_fn):
                    offline = False
                continue
            if raw in {"/offline", "/model"}:
                offline = raw == "/offline"
                output_fn("已选择离线规则模式。" if offline else "已恢复模型咨询。")
                continue
            if raw == "/debug":
                debug = not debug
                output_fn("调试展示已开启。" if debug else "调试展示已关闭。")
                continue
            if expert_id is None:
                expert_id = EXPERTS.get(raw)
                if expert_id is None:
                    output_fn("请输入 1 或 2 选择专家。")
                else:
                    service.session(expert_id)
                    output_fn(role_introduction(expert_id))
                continue
            session = service.session(expert_id)
            latest = session.last_turn.reply if session.last_turn else None
            if raw == "/new":
                service.new(expert_id)
                output_fn("已开始新的对话。")
                continue
            if raw == "/profile":
                from pydantic_core import to_jsonable_python
                output_fn(json.dumps(to_jsonable_python(session.visible_profile()), ensure_ascii=False, indent=2))
                continue
            if raw == "/usage":
                output_fn(json.dumps(dict(current_turn=latest.usage if latest else None,
                                          session=service.usage(expert_id)), ensure_ascii=False, indent=2))
                continue
            if raw == "/json":
                output_fn("尚无本轮结果。" if latest is None else json.dumps(latest.as_dict(), ensure_ascii=False, indent=2))
                continue
            if raw == "/details":
                output_fn("详细依据、工具与计算记录")
                if latest:
                    output_fn(json.dumps(dict(tools=latest.tool_events, warnings=latest.warnings,
                                              timings=latest.timings), ensure_ascii=False, indent=2))
                if session.last_result:
                    output_fn(session.last_result.model_dump_json(indent=2))
                continue
            if raw == "/plan" or raw.startswith("/plan "):
                result = session.last_result
                if result is None:
                    output_fn("当前尚无已生成方案。")
                else:
                    if session.last_result_stale:
                        output_fn("这是条件变更前的历史方案，需要重新核对后才能按当前条件使用。")
                    day_key = raw[6:].strip() if raw.startswith("/plan ") else None
                    if day_key and isinstance(result.structured_artifact, NutritionArtifact):
                        day = result.structured_artifact.daily_plans.get(day_key)
                        if day:
                            revision_line = _revision_summary(result.structured_artifact, day_key)
                            if revision_line:
                                output_fn(revision_line)
                            _render_plan_days(
                                {day_key: day}, output_fn, title=f"{day_key}餐单",
                                uncertainties=result.uncertainties,
                                answer=result.chat_message,
                            )
                        else:
                            output_fn("该日期不在已生成方案内。")
                    else:
                        if isinstance(result.structured_artifact, NutritionArtifact):
                            _render_weekly_plan(result.structured_artifact, output_fn,
                                                uncertainties=result.uncertainties,
                                                answer=result.chat_message)
                        else:
                            output_fn("当前产物不是餐单。")
                continue
            if raw.startswith("/") and raw != "/retry":
                output_fn("未知命令，可用 /help 查看说明。")
                continue
            try:
                from agents.safety_redflags import safety_alerts
                announced = [] if raw == "/retry" else safety_alerts(raw, session.state())
                for alert in announced:
                    output_fn("安全提醒：" + alert)
                if raw == "/retry":
                    reply = service.retry(expert_id)
                else:
                    reply = service.send_offline(expert_id, raw) if offline else service.send(expert_id, raw)
                render_dialogue(reply, output_fn, debug=debug, announced_alerts=announced)
            except ValueError:
                output_fn("当前请求未完成或没有可重试的请求，可用 /help 查看操作。")
            except Exception:
                output_fn("本次咨询未完成，已保留当前会话，可稍后重试。")
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        model_logger.removeFilter(log_filter)
        service.close()
    output_fn("已退出，当前会话已清除，人工健康输入未写入文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
