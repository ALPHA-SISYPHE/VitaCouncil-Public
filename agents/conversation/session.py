"""Small in-memory turn/history holder; it performs no language parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import uuid4

from core.schemas import ExpertResult, UserHealthProfile


@dataclass
class Turn:
    raw_text: str
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    reply: Any = None


@dataclass
class ConsultationSession:
    expert_id: str
    today: date = field(default_factory=date.today)
    session_id: str = field(default_factory=lambda: "consult_" + uuid4().hex)
    profile: UserHealthProfile = field(init=False)
    history: list[dict] = field(default_factory=list)
    last_result: ExpertResult | None = None
    last_result_stale: bool = False
    last_turn: Turn | None = None
    ledger_keys: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.expert_id not in {"risk_auditor", "nutritionist"}:
            raise ValueError("只能选择风控或营养专家")
        self.profile = UserHealthProfile(raw_text="尚未输入", plan_start_date=self.today.isoformat())

    def begin(self, raw_text: str) -> Turn:
        if not raw_text.strip():
            raise ValueError("输入不能为空")
        turn = Turn(raw_text.strip())
        self.last_turn = turn
        self.profile = self.profile.model_copy(update={"raw_text": turn.raw_text})
        return turn

    def recent_history(self, limit: int | None = 16) -> list[dict]:
        selected = self.history if limit is None else self.history[-limit:]
        return [{key: item[key] for key in ("role", "content", "turn_id") if key in item}
                for item in selected]

    def remember(self, turn: Turn, answer: str) -> None:
        self.history = [item for item in self.history if item.get("turn_id") != turn.turn_id]
        self.history.extend([
            {"role": "user", "content": turn.raw_text, "turn_id": turn.turn_id},
            {"role": "assistant", "content": answer, "turn_id": turn.turn_id},
        ])

    def visible_profile(self) -> dict:
        return self.profile.model_dump(mode="json", exclude={"raw_text"})

    def state(self) -> dict:
        return {"health_states": {}, "extensions": {}, "pending": [],
                "active_quotes": [item["content"] for item in self.history if item["role"] == "user"]}

    def clear(self) -> None:
        self.history.clear()
        self.last_result = None
        self.last_result_stale = False
        self.last_turn = None
        self.ledger_keys.clear()
        self.profile = UserHealthProfile(raw_text="尚未输入", plan_start_date=self.today.isoformat())
