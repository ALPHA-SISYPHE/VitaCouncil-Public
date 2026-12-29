"""PM-only live verification: two synthetic conversations, ecnu-max, at most 20 requests.

Run only after offline checks. Private scenario JSON may replace the synthetic
prompts: {"sessions": [{"expert_id": "nutritionist", "turns": ["...", "...", "..."]},
{"expert_id": "risk_auditor", "turns": ["...", "...", "..."]}]}.
Prompts are preserved verbatim in the private output. No credentials are recorded.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from agents.conversation.dialogue import ConsultationService
from core.model_client import ModelCallError, ModelConfig, redact
from scripts.medical_model_probe import RecordingManager, temporary_configuration

MODEL = "ecnu-max"
MAX_CALLS = 20
SHORT_OUTPUT = "本次为合成验证。自然答复保持简洁，通常不超过180字；工具请求只提交必要字段。保留必要的不确定性及行动建议。"
DEFAULT_SCENARIOS = {"sessions": [
    {"expert_id": "nutritionist", "turns": [
        "合成案例：我明天午餐在食堂吃，预算18元。请先给一份可执行的午餐建议，并说明估算依据。",
        "午餐预算改成12元，不吃鸡蛋，其他条件沿用。请调整刚才的建议。",
        "后天晚餐是菜单和费用都还不知道的聚餐，先帮我记录成外食未知项。"]},
    {"expert_id": "risk_auditor", "turns": [
        "合成案例：我34岁，昨天在家测血压146/92 mmHg，没有不适。这能直接说明我患高血压吗？",
        "补充：刚才那个读数其实是我家人的，不是我的。请更正判断。",
        "关于家人的这个读数，复测时应该记录什么，什么情况需要及时就医？"]},
]}


def load_scenarios(path: Path | None = None) -> list[dict]:
    doc = json.loads(path.read_text(encoding="utf-8-sig")) if path else DEFAULT_SCENARIOS
    if not isinstance(doc, dict) or set(doc) != {"sessions"} or not isinstance(doc["sessions"], list):
        raise ValueError("Scenario JSON requires only a sessions array")
    sessions = doc["sessions"]
    if len(sessions) != 2 or [item.get("expert_id") for item in sessions if isinstance(item, dict)] != ["nutritionist", "risk_auditor"]:
        raise ValueError("Require nutritionist then risk_auditor sessions")
    for item in sessions:
        if set(item) != {"expert_id", "turns"} or not isinstance(item["turns"], list) or not 1 <= len(item["turns"]) <= 3:
            raise ValueError("Each session requires one to three user turns")
        if any(not isinstance(text, str) or not text.strip() for text in item["turns"]):
            raise ValueError("User turns must be nonempty strings")
    return sessions


class CappedRecordingManager(RecordingManager):
    """A's client/ledger performs all requests; the guard runs before transport."""
    def __init__(self, *, call_limit: int = MAX_CALLS, **kwargs):
        if not 1 <= call_limit <= MAX_CALLS:
            raise ValueError("call_limit must be between 1 and 20")
        super().__init__(max_retries=0, timeout=60, **kwargs)
        self.call_limit = call_limit
        self.started_calls = 0
        self.cap_reached = False
        self._cap_lock = threading.Lock()

    def call(self, messages, *, max_retries=None):
        with self._cap_lock:
            if self.started_calls >= self.call_limit:
                self.cap_reached = True
                raise ModelCallError("Live verification request cap reached")
            assert self.model == MODEL, "Unexpected model before request"
            self.started_calls += 1
        concise = [{"role": "system", "content": SHORT_OUTPUT}, *messages]
        return super().call(concise, max_retries=0)


def artifact_summary(artifact) -> dict:
    days = getattr(artifact, "daily_plans", None)
    if days is not None:
        return {"kind": "nutrition", "dates": list(days),
            "meal_count": sum(len(day.meals) for day in days.values()),
            "days": {key: {"meal_count": len(day.meals), "total_cost_rmb": day.total_cost_rmb,
                "known_cost_subtotal_rmb": getattr(day, "known_cost_subtotal_rmb", None),
                "budget_passed": day.budget_passed,
                "unknown_cost_meals": sum(meal.cost_rmb is None for meal in day.meals),
                "meal_kinds": [getattr(meal, "meal_kind", "catalog") for meal in day.meals]}
                for key, day in days.items()}}
    return {"kind": "risk", "risk_flags": list(getattr(artifact, "risk_flags", [])),
            "redlines": list(getattr(artifact, "redlines", []))}


def _scrub(value, secret: str):
    if isinstance(value, str):
        return redact(value.replace(secret, "***") if secret else value)
    if isinstance(value, dict):
        return {key: _scrub(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, secret) for item in value]
    return value


def run_probe(output: Path, sessions: list[dict], *, key_file: Path | None = None,
              today: date | None = None, private_scenarios: bool = False, max_calls: int = MAX_CALLS) -> int:
    record = {"mode": "real_synthetic_multiturn_verification", "requested_model": MODEL,
              "recorded_at": datetime.now(timezone.utc).isoformat(), "request_cap": max_calls,
              "private_scenarios": private_scenarios, "sessions": [], "calls": [],
              "scope": "Observed model behavior only; transport success is not a clinical or nutrition-quality pass."}
    started = time.perf_counter()
    secret = ""
    manager = None
    service = None
    failed = False
    try:
        with temporary_configuration(key_file):
            # The reused helper defaults to ecnu-plus. Override *inside* its context.
            os.environ["OPENAI_MODEL"] = MODEL
            config = ModelConfig.from_env()
            assert config.model == MODEL, "ModelConfig must select ecnu-max"
            secret = config.api_key
            record["configured_model"] = config.model
            manager = CappedRecordingManager(call_limit=max_calls)
            assert manager.model == MODEL, "A manager must select ecnu-max"
            service = ConsultationService(manager=manager, today=today or date.today())
            for scenario in sessions:
                session_record = {"expert_id": scenario["expert_id"], "turns": []}
                record["sessions"].append(session_record)
                for raw in scenario["turns"]:
                    before = len(manager.request_records)
                    response_before = len(manager.semantic_responses)
                    reply = service.send(scenario["expert_id"], raw)
                    result = reply.result
                    artifact = result.structured_artifact if result else None
                    metadata = getattr(artifact, "planning_audit", getattr(artifact, "assessment_metadata", {})) or {}
                    session_record["turns"].append({"user": raw, "answer": reply.answer,
                        "status": reply.status, "safety_alerts": reply.safety_alerts,
                        "warnings": reply.warnings, "retryable": reply.retryable,
                        "tool_events": reply.tool_events, "tool_trace": metadata.get("tool_trace", []),
                        "usage": reply.usage, "elapsed_seconds": reply.elapsed_seconds,
                        "calls": manager.request_records[before:],
                        "model_responses": manager.semantic_responses[response_before:],
                        "artifact_summary": artifact_summary(artifact),
                        "result": result.model_dump(mode="json") if result else None})
                    print(json.dumps({"expert_id": scenario["expert_id"], "turn": len(session_record["turns"]),
                        "status": reply.status, "recorded_calls": len(manager.request_records)}, ensure_ascii=False), flush=True)
                    if reply.retryable or any(not row["ok"] for row in manager.request_records[before:]):
                        raise ModelCallError("Live verification stopped after transport failure; no retry")
                session_record["usage"] = service.usage(scenario["expert_id"])
            record["calls"] = manager.request_records
            assert len(record["calls"]) <= max_calls, "Request ledger exceeded cap"
            assert all(call["model"] == MODEL for call in record["calls"]), "Ledger contains a different model"
            record["checks"] = {"configured_ecnu_max": config.model == MODEL,
                "all_recorded_calls_ecnu_max": bool(record["calls"]) and all(call["model"] == MODEL for call in record["calls"]),
                "request_cap_respected": len(record["calls"]) <= MAX_CALLS,
                "all_requested_turns_recorded": sum(len(item["turns"]) for item in record["sessions"]) == sum(len(item["turns"]) for item in sessions),
                "all_transports_succeeded": bool(record["calls"]) and all(call["ok"] for call in record["calls"]),
                "no_cap_exhaustion": not manager.cap_reached}
            failed = not all(record["checks"].values())
    except Exception as exc:
        failed = True
        record["error_type"] = type(exc).__name__
        if manager:
            record["calls"] = manager.request_records
    finally:
        if manager:
            record["model_responses"] = manager.semantic_responses
            record["started_calls"] = manager.started_calls
            record["cap_reached"] = manager.cap_reached
        if service:
            service.close()
        record["actual_models"] = sorted({call["model"] for call in record["calls"]})
        record["token_totals"] = {name: sum(call[name] for call in record["calls"] if call[name] is not None)
            for name in ("prompt_tokens", "completion_tokens")}
        record["token_usage_complete"] = bool(record["calls"]) and all(call["prompt_tokens"] is not None and call["completion_tokens"] is not None for call in record["calls"])
        record["estimated_cost_rmb"] = None
        record["cost_note"] = "No tariff supplied; token ledger is actual, monetary cost is not inferred."
        record["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        record["transport_verification_status"] = "failed_or_partial" if failed else "completed"
        record["quality_verdict"] = "requires_human_review_of_answers_and_tool_traces"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(_scrub(record, secret), ensure_ascii=False, indent=2, default=str, allow_nan=False), encoding="utf-8")
    print(json.dumps({"model": record.get("configured_model"), "calls": len(record["calls"]),
                      "transport_verification_status": record["transport_verification_status"],
                      "quality_verdict": record["quality_verdict"], "output": str(output)}, ensure_ascii=False))
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, help="Read an already authorized local key; never record it")
    parser.add_argument("--scenarios", type=Path, help="Private synthetic scenario JSON; prompts are not rewritten")
    parser.add_argument("--output", type=Path, default=ROOT / "eval" / "live15_verification.json")
    parser.add_argument("--today", type=date.fromisoformat, help="Optional deterministic planning date YYYY-MM-DD")
    parser.add_argument("--expert", choices=("nutritionist", "risk_auditor"), help="Run only one specialist from the validated private scenario file")
    parser.add_argument("--max-calls", type=int, choices=range(1, MAX_CALLS + 1), default=MAX_CALLS)
    parser.add_argument("--validate-only", action="store_true", help="Validate scenario shape; never configure or call a model")
    args = parser.parse_args(argv)
    try:
        sessions = load_scenarios(args.scenarios)
        if args.expert:
            sessions = [item for item in sessions if item["expert_id"] == args.expert]
        if args.validate_only:
            print(json.dumps({"valid": True, "sessions": len(sessions), "turns": sum(len(item["turns"]) for item in sessions), "live_calls": 0}))
            return 0
        return run_probe(args.output, sessions, key_file=args.key_file, today=args.today,
                         private_scenarios=args.scenarios is not None, max_calls=args.max_calls)
    except Exception as exc:
        print(f"Verification setup incomplete ({type(exc).__name__}); no exception body printed.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
