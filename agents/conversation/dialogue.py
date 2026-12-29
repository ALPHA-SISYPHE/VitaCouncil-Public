"""Minimal presentation facade over the independent expert agents."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from core import model_client
from core.model_client import ModelCallError, ModelConfigError
from core.schemas import ExpertResult, NutritionArtifact, TokenUsage


@dataclass
class DialogueReply:
    expert_id: str
    turn_id: str
    answer: str
    status: str
    safety_alerts: list[str] = field(default_factory=list)
    result: ExpertResult | None = None
    tool_events: list[dict] = field(default_factory=list)
    parser_status: str = "not_used_live"
    warnings: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    context: dict = field(default_factory=dict)
    retryable: bool = False
    decision_rounds: int = 0
    timings: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        from pydantic_core import to_jsonable_python
        return to_jsonable_python(self.__dict__)


class ConsultationService:
    """Two independent in-memory expert conversations over the live agents."""

    def __init__(self, *, manager: model_client.ModelCallManager | None = None,
                 parser=None, today: date | None = None, max_tool_rounds: int = 3):
        self.manager = manager or model_client.ModelCallManager()
        self.today = today or date.today()
        self.sessions: dict[str, Any] = {}

    def session(self, expert_id: str):
        from agents.conversation.session import ConsultationSession
        if expert_id not in self.sessions:
            self.sessions[expert_id] = ConsultationSession(expert_id, today=self.today)
        return self.sessions[expert_id]

    def new(self, expert_id: str):
        old = self.sessions.pop(expert_id, None)
        if old:
            old.clear()
        return self.session(expert_id)

    def close(self) -> None:
        for session in self.sessions.values():
            session.clear()
        self.sessions.clear()

    def send(self, expert_id: str, raw_text: str) -> DialogueReply:
        session = self.session(expert_id)
        return self._run(session, session.begin(raw_text))

    def send_offline(self, expert_id: str, raw_text: str) -> DialogueReply:
        from agents.safety_redflags import safety_alerts
        started = time.perf_counter()
        session = self.session(expert_id)
        turn = session.begin(raw_text)
        alerts = safety_alerts(raw_text) if expert_id == "risk_auditor" else []
        if expert_id == "risk_auditor":
            answer = ("离线模式发现需要优先处理的安全信号。\n" + "\n".join(alerts)
                      if alerts else "离线模式只能检查有限的急症红旗，不能据此判断没有风险。")
        else:
            answer = "离线模式不提供个性化营养规划或精确营养数值，请恢复模型咨询继续。"
        reply = DialogueReply(expert_id, turn.turn_id, answer, "offline", safety_alerts=alerts,
                              warnings=["当前为有限的离线安全兜底。"],
                              usage=self._usage(session.ledger_keys),
                              elapsed_seconds=round(time.perf_counter() - started, 3))
        turn.reply = reply
        session.remember(turn, answer)
        return reply

    def retry(self, expert_id: str) -> DialogueReply:
        session = self.session(expert_id)
        turn = session.last_turn
        if turn is None or turn.reply is None or not turn.reply.retryable:
            raise ValueError("当前没有需要重试的请求")
        return self._run(session, turn, retry=True)

    def usage(self, expert_id: str) -> dict:
        return self._usage(self.session(expert_id).ledger_keys)

    def _usage(self, scopes: list[str]) -> dict:
        values = [self.manager.summarize(scope) for scope in dict.fromkeys(scopes)]
        calls = [record for scope in scopes for record in self.manager.records(scope)]
        summary = TokenUsage(
            prompt_tokens=sum(item.prompt_tokens for item in values),
            completion_tokens=sum(item.completion_tokens for item in values),
            total_tokens=sum(item.total_tokens for item in values),
            llm_calls=sum(item.llm_calls for item in values),
            estimated_cost_rmb=(sum(item.estimated_cost_rmb for item in values)
                                if values and all(item.estimated_cost_rmb is not None for item in values) else None),
        )
        return {"total": summary.model_dump(mode="json"), "calls": [record.__dict__ for record in calls]}

    def _run(self, session, turn, retry: bool = False) -> DialogueReply:
        from agents.registry import ExpertRegistry
        from agents.nutritionist import Nutritionist
        from agents.risk_auditor import RiskAuditor
        from agents.safety_redflags import safety_alerts
        from core.artifacts import ArtifactSlot, artifact_scope, canonical_result
        from core.model_client import install_manager
        from core.schemas import BlackboardContext, ExpertId, LatestArtifact, UserHealthProfile

        started = time.perf_counter()
        current_text = turn.raw_text
        profile = UserHealthProfile.model_validate(session.profile.model_dump(mode="python"))
        profile.raw_text = current_text
        profile.plan_start_date = session.today.isoformat()
        expert_id = ExpertId(session.expert_id)
        history = [item for item in session.recent_history(limit=None) if not retry or item.get("turn_id") != turn.turn_id]
        latest = {}
        previous = session.last_result if not session.last_result_stale else None
        if previous is not None:
            latest[expert_id] = LatestArtifact(
                expert_id=expert_id, artifact_id=previous.artifact_id,
                artifact_version=previous.artifact_version, structured_artifact=previous.structured_artifact)
        context = BlackboardContext(latest_artifacts=latest,
                                    memory_hints={"conversation_history": history,
                                                  "allow_plan_window_change": session.expert_id == "nutritionist"})
        registry = ExpertRegistry()
        registry.register(RiskAuditor() if session.expert_id == "risk_auditor" else Nutritionist())
        version = previous.artifact_version + 1 if previous is not None else 1
        scope = f"chat_{session.session_id}_{turn.turn_id}"
        slot = ArtifactSlot(expert_id, f"{session.expert_id}_{scope}_v{version}", version,
                            previous.artifact_id if previous is not None else None)
        before = len(self.manager.records(scope))
        if scope not in session.ledger_keys:
            session.ledger_keys.append(scope)
        try:
            with install_manager(self.manager), self.manager.activate(scope), artifact_scope(slot):
                result = registry.invoke(session.expert_id, profile, context)
                canonical_start = profile.plan_start_date
                if isinstance(result.structured_artifact, NutritionArtifact):
                    days = sorted(result.structured_artifact.daily_plans)
                    start = date.fromisoformat(days[0])
                    if days != [(start + timedelta(days=i)).isoformat() for i in range(7)]:
                        raise ModelCallError("Nutrition date window failed validation")
                    canonical_start = days[0]
                result, _ = canonical_result(
                    result, slot, self.manager.summarize(scope, since=before),
                    known_evidence=({item.evidence_id: item for item in previous.evidences} if previous else {}),
                    known_judgments=({item.node_id for item in previous.judgments} if previous else set()),
                    known_conflicts=({item.conflict_id: item for item in previous.conflicts} if previous else {}),
                    start_date=canonical_start,
                )
        except (ModelCallError, ModelConfigError, TimeoutError) as exc:
            answer = "我现在没能完成可靠核对，可以稍后重试。"
            reply = DialogueReply(session.expert_id, turn.turn_id, answer, "failed", retryable=True,
                                  warnings=[type(exc).__name__], elapsed_seconds=round(time.perf_counter() - started, 3),
                                  usage=self.manager.summarize(scope).model_dump(mode="json"))
            turn.reply = reply
            session.remember(turn, answer)
            return reply

        artifact = result.structured_artifact
        metadata = getattr(artifact, "assessment_metadata", None)
        if not isinstance(metadata, dict):
            metadata = getattr(artifact, "planning_audit", {}) or {}
        tool_trace = metadata.get("tool_trace", [])
        events = [{"name": item.get("tool"), "arguments": item.get("arguments", {}),
                   "ok": item.get("result", {}).get("status") not in {"tool_error", "rejected"},
                   "data": item.get("result", {}), "round": index + 1}
                  for index, item in enumerate(tool_trace) if item.get("kind") == "tool_call"]
        alerts = safety_alerts(current_text) if session.expert_id == "risk_auditor" else []
        answer = result.chat_message
        for alert in alerts:
            if alert not in answer:
                answer = alert + "\n\n" + answer
        usage = result.token_usage.model_dump(mode="json")
        reply = DialogueReply(
            session.expert_id, turn.turn_id, answer,
            "partial" if result.uncertainties and any("失败" in item or "上限" in item or "校验" in item for item in result.uncertainties) else "completed",
            safety_alerts=alerts, result=result, tool_events=events, parser_status="not_used_live",
            warnings=list(result.uncertainties), usage=usage,
            elapsed_seconds=round(time.perf_counter() - started, 3), context={"current_raw_text": current_text},
            retryable=any("模型调用失败" in item for item in result.uncertainties), decision_rounds=usage.get("llm_calls", 0),
            timings={"parser": 0.0, "expert_decision": round(time.perf_counter() - started, 3),
                     "tool_execution": 0.0, "final_response": 0.0})
        session.last_result = result
        session.last_result_stale = False
        if scope not in session.ledger_keys:
            session.ledger_keys.append(scope)
        turn.reply = reply
        session.remember(turn, answer)
        return reply


def week_request(raw: str) -> bool:
    """Compatibility helper for scripts; runtime intent comes from the LLM."""
    del raw
    return False


def model_tool_view(name: str, data: Any) -> Any:
    del name
    return data


__all__ = ["ConsultationService", "DialogueReply", "week_request", "model_tool_view"]
