"""Interactive terminal chat for C's model-led fitness expert."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import os
import sys
import time

from agents.fitness_schedule import FitnessScheduleExpert
from agents.live_fitness import OFFLINE_NOTE
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager, install_manager, redact
from core.schemas import (
    BlackboardContext, ExpertId, ExpertResult, FitnessArtifact, LatestArtifact,
    ScheduleSlot, UserHealthProfile,
)
from examples.fitness_live_probe import configure_model_for_probe


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_ALIASES = {
    "周一": "Mon", "星期一": "Mon", "Mon": "Mon",
    "周二": "Tue", "星期二": "Tue", "Tue": "Tue",
    "周三": "Wed", "星期三": "Wed", "Wed": "Wed",
    "周四": "Thu", "星期四": "Thu", "Thu": "Thu",
    "周五": "Fri", "星期五": "Fri", "Fri": "Fri",
    "周六": "Sat", "星期六": "Sat", "Sat": "Sat",
    "周日": "Sun", "周天": "Sun", "星期日": "Sun", "星期天": "Sun", "Sun": "Sun",
}


def _valid_clock(value: str) -> str:
    try:
        parsed = datetime.strptime(value, "%H:%M")
    except ValueError:
        raise ValueError("时间须为 HH:MM，例如 21:00") from None
    return parsed.strftime("%H:%M")


def _parse_sleep(value: str) -> str:
    text = value.strip().replace("–", "-").replace("—", "-")
    if text.count("-") != 1:
        raise ValueError("睡眠窗口须写成 23:00-07:00")
    start, end = text.split("-", 1)
    return f"{_valid_clock(start.strip())}-{_valid_clock(end.strip())}"


def _parse_fixed(text: str) -> ScheduleSlot:
    parts = text.strip().split(maxsplit=3)
    if len(parts) != 4:
        raise ValueError("固定安排格式：星期 开始 结束 名称，例如 Tue 19:00 20:00 组会")
    day_text, start, end, label = parts
    day = DAY_ALIASES.get(day_text) or DAY_ALIASES.get(day_text.capitalize())
    if day not in WEEKDAYS:
        raise ValueError("星期须为 Mon/Tue/Wed/Thu/Fri/Sat/Sun，或周一至周日")
    return ScheduleSlot(
        day_of_week=day, start_time=_valid_clock(start), end_time=_valid_clock(end),
        label=label.strip() or "固定安排", is_fixed=True,
    )


def _week_start() -> str:
    today = date.today()
    return (today - timedelta(days=today.weekday())).isoformat()


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


@dataclass(frozen=True)
class CommandOutcome:
    """One slash-command result; only /retry hands a message back to the chat loop."""

    should_exit: bool = False
    retry_message: str | None = None


class AgentTurnError(RuntimeError):
    """A recoverable model/tool-loop failure that must not replace prior state."""

    def __init__(self, reasons: list[str], *, attempts: int) -> None:
        self.reasons = list(dict.fromkeys(reason for reason in reasons if reason))
        self.attempts = attempts
        detail = "；".join(self.reasons) or "模型未返回可用结果"
        super().__init__(f"已尝试 {attempts} 次仍未完成：{detail}")


def _is_offline_fallback(result: ExpertResult) -> bool:
    audit = getattr(result.structured_artifact, "planning_audit", None)
    return (
        (isinstance(audit, dict) and audit.get("mode") == "offline_fallback")
        or any(item == OFFLINE_NOTE for item in result.uncertainties)
        or result.chat_message.startswith("离线规则兜底：")
    )


def _failure_reasons(result: ExpertResult) -> list[str]:
    audit = getattr(result.structured_artifact, "planning_audit", None)
    raw: list[str] = []
    if isinstance(audit, dict) and isinstance(audit.get("warnings"), list):
        raw.extend(str(item) for item in audit["warnings"] if str(item).strip())
    if not raw:
        raw.extend(
            item for item in result.uncertainties
            if item and item != OFFLINE_NOTE
            and any(word in item for word in ("模型", "工具", "上限"))
        )
    reasons = [redact(item).strip() for item in raw]
    return list(dict.fromkeys(reason for reason in reasons if reason)) or ["模型未返回可用结果"]


def _is_empty_consultation(result: ExpertResult) -> bool:
    artifact = result.structured_artifact
    audit = getattr(artifact, "planning_audit", None)
    return (
        isinstance(artifact, FitnessArtifact)
        and not artifact.exercise_sessions
        and isinstance(audit, dict)
        and audit.get("reason") == "consultation"
    )


def _has_committed_schedule(result: ExpertResult | None) -> bool:
    if result is None or not isinstance(result.structured_artifact, FitnessArtifact):
        return False
    audit = getattr(result.structured_artifact, "planning_audit", None)
    return bool(result.structured_artifact.exercise_sessions) and not (
        isinstance(audit, dict) and audit.get("reason") == "red_flag"
    )


class FitnessChatSession:
    """Stateful CLI wrapper over FitnessScheduleExpert; each user turn is one expert call."""

    def __init__(
        self,
        *,
        manager: ModelCallManager | None = None,
        max_attempts: int = 2,
        retry_delay: float = 1.0,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts 须至少为 1")
        # ECNU 的真实响应可能超过 A 客户端的 30 秒默认值；这里只在交互层放宽。
        self.manager = manager or ModelCallManager(timeout=120.0)
        self.max_attempts = max_attempts
        self.retry_delay = max(0.0, retry_delay)
        self.history: list[dict[str, str]] = []
        self.last_result: ExpertResult | None = None
        self.last_failed_message: str | None = None
        self.turn = 0
        self.weight_kg: float | None = None
        self.sleep_window: str | None = None
        self.fixed_schedule: list[ScheduleSlot] = []

    def _profile(self, message: str) -> UserHealthProfile:
        return UserHealthProfile(
            raw_text=message,
            plan_start_date=_week_start(),
            weight_kg=self.weight_kg,
            sleep_window=self.sleep_window,
            fixed_schedule=[slot.model_copy(deep=True) for slot in self.fixed_schedule],
        )

    def _context(self) -> BlackboardContext:
        latest: dict[ExpertId, LatestArtifact] = {}
        if self.last_result is not None:
            artifact = self.last_result.structured_artifact
            audit = getattr(artifact, "planning_audit", None)
            is_red_flag = isinstance(audit, dict) and audit.get("reason") == "red_flag"
            if isinstance(artifact, FitnessArtifact) and artifact.exercise_sessions and not is_red_flag:
                latest[ExpertId.FITNESS_SCHEDULE] = LatestArtifact(
                    expert_id=ExpertId.FITNESS_SCHEDULE,
                    artifact_id=self.last_result.artifact_id,
                    artifact_version=self.last_result.artifact_version,
                    structured_artifact=artifact,
                )
        return BlackboardContext(
            latest_artifacts=latest,
            memory_hints={"conversation_history": list(self.history)},
        )

    def _run_expert_once(
        self,
        profile: UserHealthProfile,
        context: BlackboardContext,
        *,
        turn: int,
        previous_id: str | None,
    ) -> ExpertResult:
        slot = ArtifactSlot(
            ExpertId.FITNESS_SCHEDULE,
            f"fitness_chat_{turn}",
            1 if previous_id is None else 2,
            previous_id,
        )
        with install_manager(self.manager), self.manager.activate("fitness-chat"):
            with artifact_scope(slot):
                return FitnessScheduleExpert().run(profile, context)

    def send(self, message: str) -> ExpertResult:
        message = message.strip()
        if not message:
            raise ValueError("消息不能为空")
        profile = self._profile(message)
        context = self._context()
        next_turn = self.turn + 1
        previous_id = self.last_result.artifact_id if self.last_result is not None else None
        failures: list[str] = []

        for attempt in range(1, self.max_attempts + 1):
            try:
                result = self._run_expert_once(
                    profile, context, turn=next_turn, previous_id=previous_id,
                )
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {redact(str(exc)).strip() or '未知错误'}")
            else:
                if not _is_offline_fallback(result):
                    self.turn = next_turn
                    if not (_has_committed_schedule(self.last_result) and _is_empty_consultation(result)):
                        self.last_result = result
                    self.last_failed_message = None
                    self.history.extend([
                        {"role": "user", "content": message},
                        {"role": "assistant", "content": result.chat_message},
                    ])
                    return result
                failures.extend(_failure_reasons(result))
            if attempt < self.max_attempts and self.retry_delay:
                time.sleep(self.retry_delay)

        # Never replace the prior plan or append a failed turn to model-visible history.
        self.last_failed_message = message
        raise AgentTurnError(failures, attempts=self.max_attempts)

    def retry_last(self) -> ExpertResult:
        if not self.last_failed_message:
            raise ValueError("没有可重试的失败消息。")
        return self.send(self.last_failed_message)

    def reset(self) -> None:
        self.history.clear()
        self.last_result = None
        self.last_failed_message = None

    def handle_command(self, line: str) -> CommandOutcome:
        """Handle one slash command without sending a model request."""
        parts = line.strip().split()
        command = parts[0].lower()
        if command in {"/quit", "/exit"}:
            return CommandOutcome(should_exit=True)
        if command == "/help":
            print(
                "直接输入自然语言即可。可用命令：\n"
                "  /weight 60              设置体重 kg\n"
                "  /sleep 23:00-07:00      设置睡眠窗口\n"
                "  /fixed Tue 19:00 20:00 组会  添加固定安排\n"
                "  /clear-fixed            清空固定安排\n"
                "  /profile                查看当前结构化资料\n"
                "  /plan                   查看上一次生成的计划\n"
                "  /retry                  重发上一轮失败的请求\n"
                "  /new                    清空本轮对话历史\n"
                "  /quit                   退出"
            )
        elif command == "/retry":
            if self.last_failed_message is None:
                print("没有可重试的失败消息。")
            else:
                return CommandOutcome(retry_message=self.last_failed_message)
        elif command == "/new":
            self.reset()
            print("对话历史已清空；体重、睡眠和固定安排设置保留。")
        elif command == "/weight":
            if len(parts) != 2:
                print("用法：/weight 60")
            else:
                try:
                    value = float(parts[1])
                    if not 0 < value <= 500:
                        raise ValueError
                    self.weight_kg = value
                    print(f"体重已设置为 {value:g} kg。")
                except ValueError:
                    print("体重须为 0 到 500 之间的数字。")
        elif command == "/sleep":
            if len(parts) != 2:
                print("用法：/sleep 23:00-07:00")
            else:
                try:
                    self.sleep_window = _parse_sleep(parts[1])
                    print(f"睡眠窗口已设置为 {self.sleep_window}。")
                except ValueError as exc:
                    print(str(exc))
        elif command == "/fixed":
            try:
                slot = _parse_fixed(" ".join(parts[1:]))
                self.fixed_schedule.append(slot)
                print(f"已添加固定安排：{slot.day_of_week} {slot.start_time}-{slot.end_time} {slot.label}")
            except ValueError as exc:
                print(str(exc))
        elif command == "/clear-fixed":
            self.fixed_schedule.clear()
            print("固定安排已清空。")
        elif command == "/profile":
            sleeps = self.sleep_window or "未设置"
            weight = f"{self.weight_kg:g} kg" if self.weight_kg is not None else "未设置"
            print(f"体重：{weight}；睡眠：{sleeps}；规划窗口：{_week_start()} 起七天")
            if not self.fixed_schedule:
                print("固定安排：无")
            else:
                for item in self.fixed_schedule:
                    print(f"固定安排：{item.day_of_week} {item.start_time}-{item.end_time} {item.label}")
        elif command == "/plan":
            self.print_last_plan()
        else:
            print("未知命令，输入 /help 查看可用命令。")
        return CommandOutcome()

    def print_last_plan(self) -> None:
        if self.last_result is None:
            print("还没有生成过计划。")
            return
        artifact = self.last_result.structured_artifact
        if isinstance(artifact, FitnessArtifact) and artifact.exercise_sessions:
            for item in artifact.exercise_sessions:
                print(f"  {item.day_of_week} {item.start_time}-{item.end_time} {item.label}")
        else:
            print("上一次结果没有常规训练安排。")


def display_result(result: ExpertResult) -> None:
    print(f"\nAgent> {result.chat_message}")
    artifact = result.structured_artifact
    if isinstance(artifact, FitnessArtifact) and artifact.exercise_sessions:
        print("\n当前计划：")
        for item in artifact.exercise_sessions:
            kcal = f"，{item.exercise_kcal:g} kcal" if item.exercise_kcal is not None else ""
            print(f"  {item.day_of_week} {item.start_time}-{item.end_time} {item.label}{kcal}")
    if result.conflicts:
        print("\n需要知道的冲突：")
        for item in result.conflicts:
            print(f"  - {_first_line(item.description)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("message", nargs="*", help="可选：发送一次消息后退出")
    parser.add_argument("--weight", type=float, help="体重 kg")
    parser.add_argument("--sleep", help="睡眠窗口，例如 23:00-07:00")
    parser.add_argument("--fixed", action="append", default=[],
                        help="固定安排：Tue 19:00 20:00 组会，可重复")
    args = parser.parse_args(argv)

    try:
        source = configure_model_for_probe()
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"模型配置来源：{source}；model={os.environ.get('OPENAI_MODEL')}")

    session = FitnessChatSession()
    try:
        if args.weight is not None:
            if not 0 < args.weight <= 500:
                raise ValueError("体重须为 0 到 500 之间的数字")
            session.weight_kg = args.weight
        if args.sleep:
            session.sleep_window = _parse_sleep(args.sleep)
        for text in args.fixed:
            session.fixed_schedule.append(_parse_fixed(text))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.message:
        try:
            result = session.send(" ".join(args.message))
        except AgentTurnError as exc:
            print(f"本轮失败：{exc}", file=sys.stderr)
            print("未输出离线规则兜底，也未写入失败轮次。", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"本轮失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        display_result(result)
        return 0

    print("VitaCouncil 行动专家已启动。直接输入自然语言；/help 查看命令，/quit 退出。")
    print("提示：每个真实模型回复可能需要 30–90 秒；瞬时失败会自动重试一次。")
    while True:
        try:
            line = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            break
        if not line:
            continue
        if line.startswith("/"):
            outcome = session.handle_command(line)
            if outcome.should_exit:
                break
            if outcome.retry_message is None:
                continue
            line = outcome.retry_message
            print("正在重试上一轮失败请求...", flush=True)
        print("Agent 正在思考并调用工具...", flush=True)
        try:
            result = session.send(line)
        except KeyboardInterrupt:
            print("已取消当前请求。")
            continue
        except AgentTurnError as exc:
            print(f"本轮失败：{exc}")
            print("上一版计划和对话历史未改动；输入 /retry 可再次重发这句话。")
            continue
        except Exception as exc:
            print(f"本轮失败：{type(exc).__name__}: {exc}")
            continue
        display_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
