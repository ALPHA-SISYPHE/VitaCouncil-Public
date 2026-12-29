"""Explicitly enabled local acceptance server. It never saves messages or credentials.

Start with the repository on PYTHONPATH. Normal product startup uses api.main:app.
Only the transport on this test instance has an aggregate budget and counters.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import httpx

from core.model_client import ModelCallManager, ModelConfig, OpenAISDKClient

MAX_CALLS = 64
MAX_TOKENS = 1_200_000
TIMEOUT = 120
MAX_OUTPUT = 8192
ENDPOINT = "https://chat.ecnu.edu.cn/open/api/v1"


class MeasuredTransport(httpx.BaseTransport):
    """Serial test-only accounting. No payloads, identifiers or model answers in the ledger."""

    def __init__(self, delegate=None, *, calls=MAX_CALLS, tokens=MAX_TOKENS):
        self.delegate = delegate or httpx.HTTPTransport(retries=0)
        self.lock = threading.Lock()
        self.stopped = False
        self.calls = min(MAX_CALLS, max(0, calls))
        self.limit = min(MAX_TOKENS, max(0, tokens))
        self.rows = []
        self.used = 0

    def close(self):
        self.delegate.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            if self.stopped or len(self.rows) >= self.calls:
                raise httpx.RequestError("Measurement stopped")
            if request.method != "POST" or str(request.url) != ENDPOINT + "/chat/completions":
                raise httpx.RequestError("Unexpected measurement endpoint")
            body = json.loads(request.content)
            if body.get("model") != "ecnu-max" or body.get("stream") or body.get("tools"):
                raise httpx.RequestError("Unexpected model or mode")
            # Reserve a conservative UTF-8 byte estimate before sending.
            if self.used + len(request.content) + 1024 + MAX_OUTPUT > self.limit:
                self.stopped = True
                raise httpx.RequestError("Measurement budget reached")
            body["max_tokens"] = MAX_OUTPUT
            headers = request.headers.copy()
            headers.pop("content-length", None)
            bounded = httpx.Request(request.method, request.url, headers=headers, json=body,
                                    extensions=request.extensions)
            row = {"n": len(self.rows) + 1, "model": "ecnu-max",
                   "bytes": len(request.content), "profile": bool(body.get("response_format"))}
            t0 = time.perf_counter()
            self.rows.append(row)
            try:
                response = self.delegate.handle_request(bounded)
                row["headers_ms"] = round((time.perf_counter() - t0) * 1000)
                row["http"] = response.status_code
                # The delegated transport returns an unread streaming response.
                # Buffer once and return the original bytes to the official SDK.
                try:
                    raw_bytes = b"".join(response.stream)
                finally:
                    response.close()
                value = httpx.Response(response.status_code, headers=response.headers, content=raw_bytes)
                if response.status_code != 200:
                    self.stopped = True
                else:
                    data = value.json()
                    usage = data.get("usage") or {}
                    if not all(type(usage.get(k)) is int and usage[k] >= 0
                               for k in ("prompt_tokens", "completion_tokens")):
                        self.stopped = True
                    else:
                        row.update(prompt=usage["prompt_tokens"], completion=usage["completion_tokens"])
                        self.used += row["prompt"] + row["completion"]
                    model = data.get("model")
                    row["response_model"] = model if model in (
                        "ecnu-max", "deepseek-flash"
                    ) else "unreported_or_other"
                    if self.used >= self.limit:
                        self.stopped = True
                return httpx.Response(response.status_code, headers=response.headers,
                                      stream=httpx.ByteStream(raw_bytes))
            except Exception as exc:
                self.stopped = True
                row["error_type"] = type(exc).__name__
                raise httpx.RequestError("Measurement unavailable") from None
            finally:
                row.update(total_ms=round((time.perf_counter() - t0) * 1000), used=self.used, stop=self.stopped)
                print(json.dumps(row), flush=True)


def publication_counts(service):
    """Compare the actual public projections without logging session IDs or content."""
    reports = []
    for sid in service.store.all_sessions():
        try:
            state = service.get_trace(sid)
            plan = state.final_plan
            if not plan:
                continue
            parent = getattr(state, "parent_session_id", None)
            earlier = service.get_trace(parent).final_plan if parent else None
        except LookupError:
            continue

        def slots(value):
            menu = getattr(value, "meal_plan", None)
            return {(key, index): meal for key, row in getattr(menu, "daily_plans", {}).items()
                    for index, meal in enumerate(row.meals)}

        def workouts(value):
            return getattr(getattr(value, "exercise_and_schedule", None), "exercise_sessions", [])

        current, prior = slots(plan), slots(earlier)
        changes = {key for key in set(current) | set(prior) if prior.get(key) != current.get(key)}
        blanks = [m for m in current.values() if m.foods in (["未安排餐位"], ["外部餐食（详情未知）"])]
        reports.append({
            "follow_up": bool(parent), "meals": len(current), "days": len({key[0] for key in current}),
            "unchanged_meals": len(current.keys() & prior.keys() - changes),
            "blank_slots": len(blanks),
            "unknown_blanks": sum(m.cost_rmb is None and m.meal_kcal is None for m in blanks),
            "workouts": len(workouts(plan)),
            "workouts_retained": bool(workouts(earlier)) and workouts(plan) == workouts(earlier),
        })
    return reports


def build_app():
    from api.main import create_app
    from core.service import EngineService

    if os.getenv("VITA_MEASURE_ECNU") != "1":
        raise RuntimeError("Explicit ECNU measurement opt-in required")
    if os.getenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on"}:
        raise RuntimeError("Use the default text channel for measurement")
    config = ModelConfig.from_env()
    if config.model != "ecnu-max" or config.base_url != ENDPOINT:
        raise RuntimeError("Check campus model configuration")
    meter = MeasuredTransport(calls=int(os.getenv("VITA_TEST_REQUESTS", str(MAX_CALLS))),
                              tokens=int(os.getenv("VITA_TEST_TOKENS", str(MAX_TOKENS))))
    manager = ModelCallManager(OpenAISDKClient(config, transport=meter), extract_profile=True,
                               max_retries=0, timeout=TIMEOUT)
    app = create_app(EngineService(model_manager=manager, clarification_timeout=None))

    @app.get("/measurement", include_in_schema=False)
    def measurement():
        return {"used": meter.used, "stop": meter.stopped, "rows": [dict(r) for r in meter.rows],
                "publications": publication_counts(app.state.service)}

    return app


if __name__ == "__main__":
    import uvicorn

    logging.disable(logging.CRITICAL)
    uvicorn.run(build_app(), host="127.0.0.1", port=8011, access_log=False, log_level="critical")
