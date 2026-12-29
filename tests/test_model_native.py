"""Real SDK serialization and exception handling with network-free HTTP responses."""
import json

import httpx
import pytest

from core import model_client as mc
from core.profile import ProfileManager
from core.profile_extract import extract_entry_profile
from core.schemas import UserHealthProfile

MESSAGES = [{"role": "user", "content": "test", "discard": "private"}]
CONFIG = mc.ModelConfig("synthetic-secret-not-a-key", "https://offline.invalid/v1", "offline")
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {
    "type": "object", "properties": {"rows": {"type": "array", "items": {"type": "integer"}}}}}}]


def response(content="ok", calls=None, usage=True):
    body = {"id": "mock", "object": "chat.completion", "model": CONFIG.model, "created": 1,
            "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                         "message": {"role": "assistant", "content": content, "tool_calls": calls}}]}
    if usage:
        body["usage"] = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    return httpx.Response(200, json=body)


def manager(handler, **kwargs):
    client = mc.OpenAISDKClient(CONFIG, transport=httpx.MockTransport(handler))
    return mc.ModelCallManager(client, retry_backoff=0, **kwargs)


def test_default_sdk_and_legacy_call(monkeypatch):
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        assert request.extensions["timeout"]["read"] == 120
        return response()

    monkeypatch.setattr(mc.ModelConfig, "from_env", classmethod(lambda cls: CONFIG))
    monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: httpx.MockTransport(handle))
    mgr = mc.ModelCallManager()
    with mc.install_manager(mgr), mgr.activate("old"):
        assert mgr.supports_native_tools and isinstance(mgr.client, mc.OpenAISDKClient)
        assert mc.call_model(MESSAGES) == "ok"
        assert mc.current_usage().total_tokens == 10
    assert seen[0]["messages"] == [{"role": "user", "content": "test"}]
    assert not {"tools", "tool_choice", "response_format"}.intersection(seen[0])


@pytest.mark.parametrize("count", [1, 3])
def test_function_call_roundtrip_and_session_isolation(count):
    calls = [{"type": "function", "id": f"c{i}", "function": {
        "name": "lookup", "arguments": json.dumps({"rows": [i]})}} for i in range(count)]
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return response(None, calls) if len(sent) == 1 else response("done")

    mgr = manager(handle)
    with mc.install_manager(mgr), mgr.activate("a") as ledger:
        result = mc.call_model_native(MESSAGES, tools=TOOLS, tool_choice="auto")
        assert result.tool_calls == calls and result.content == ""
        history = MESSAGES + [{"role": "assistant", "content": None, "discard": True,
                               "tool_calls": [dict(c, index=i) for i, c in enumerate(calls)]}]
        history.extend(dict(role="tool", tool_call_id=c["id"], content="{}", discard=True) for c in calls)
        assert mgr.call_native(history, tools=TOOLS, tool_choice="none").content == "done"
        assert ledger.usage().total_tokens == 20 and ledger.usage().llm_calls == 2
    assert not mgr.bind("b").records and not mgr.detached_ledger().records
    assert sent[0]["tools"] == TOOLS and sent[0]["tool_choice"] == "auto"
    assert sent[1]["messages"][1]["tool_calls"] == calls
    assert [r["tool_call_id"] for r in sent[1]["messages"][2:]] == [c["id"] for c in calls]
    assert "discard" not in json.dumps(sent)


@pytest.mark.parametrize("status,attempts", [(429, 3), (401, 1), (307, 1), ("timeout", 3)])
def test_no_redirect_or_hidden_sdk_retry(status, attempts, caplog):
    requests = []

    def handle(request):
        requests.append(request)
        if status == "timeout":
            raise httpx.ReadTimeout(CONFIG.api_key, request=request)
        return httpx.Response(status, headers={"Location": "https://other.invalid/"},
                              json={"error": {"message": CONFIG.api_key}})

    mgr = manager(handle, timeout=47)
    with mgr.activate("bad") as ledger:
        with pytest.raises(mc.ModelCallTimeout if status == "timeout" else mc.ModelCallError) as err:
            mgr.call_native(MESSAGES, tools=TOOLS)
    assert len(requests) == len(ledger.records) == attempts
    assert all(r.extensions["timeout"]["read"] == 47 for r in requests)
    assert all(not r.ok and r.total_tokens is None for r in ledger.records)
    assert CONFIG.api_key not in caplog.text + str(err.value) + repr(ledger.records)


def test_recovery_and_unknown_usage():
    replies = iter([httpx.Response(429), response(usage=False)])
    mgr = manager(lambda request: next(replies))
    with mgr.activate("recover") as ledger:
        assert mgr.call_native(MESSAGES, max_retries=1).content == "ok"
    assert [r.ok for r in ledger.records] == [False, True]
    assert ledger.usage().estimated_cost_rmb is None
    assert all(r.total_tokens is None for r in ledger.records)


@pytest.mark.parametrize("native", [True, False])
def test_profile_uses_json_only_with_capable_client(native):
    seen = []
    answer = json.dumps({"facts": [{"path": "age", "value": 27, "quote": "27岁", "confidence": 1}]})

    class Legacy:
        model = "legacy"

        def complete(self, messages, *, timeout):
            seen.append(messages)
            return mc.ChatCompletion("```json\n" + answer + "\n```", 7, 3)

    def handle(request):
        seen.append(json.loads(request.content))
        return response(answer)

    mgr = manager(handle) if native else mc.ModelCallManager(Legacy())
    assert mgr.supports_native_tools is native
    profile = ProfileManager.start(UserHealthProfile(raw_text="我27岁"))
    ledger = mgr.bind("profile")
    assert extract_entry_profile(profile, model_manager=mgr, ledger=ledger)
    assert profile.profile.age == 27 and len(seen) == 1
    assert ledger.usage().total_tokens == 10
    if native:
        assert seen[0]["response_format"] == {"type": "json_object"}
    else:
        with pytest.raises(mc.ModelConfigError):
            mgr.call_native(MESSAGES)
        assert not mgr.detached_ledger().records


def test_profile_rate_limit_does_not_retry_or_fall_back_to_text():
    mgr = manager(lambda request: httpx.Response(429))
    profile = ProfileManager.start(UserHealthProfile(raw_text="我27岁"))
    ledger = mgr.bind("profile")
    assert not extract_entry_profile(profile, model_manager=mgr, ledger=ledger)
    assert profile.profile.age is None and len(ledger.records) == 1 and mgr.max_retries == 2


def test_reject_unbound_tool_result_before_network():
    mgr = manager(lambda request: pytest.fail("unexpected network"))
    with pytest.raises(ValueError):
        mgr.call_native([{"role": "tool", "content": "{}"}])
    assert not mgr.detached_ledger().records


def test_parallel_sessions_keep_independent_retry_budgets():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    both = Barrier(2)

    def handle(request):
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(429)

    mgr = manager(handle)

    def run(limit):
        with mc.install_manager(mgr), mgr.activate(str(limit)) as ledger:
            mgr.max_retries = limit
            both.wait(timeout=10)
            with pytest.raises(mc.ModelCallError):
                mc.call_model_native(MESSAGES, response_format={"type": "json_object"})
            return [(row.session_id, row.attempt) for row in ledger.records]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, [0, 1])) == [[("0", 1)], [("1", 1), ("1", 2)]]
    assert mgr.max_retries == 2 and not mgr.detached_ledger().records
