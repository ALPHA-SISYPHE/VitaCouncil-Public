"""Only synthetic credentials and SDK MockTransport. No campus or NC traffic."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agents.live_runtime import run_model_tool_loop
from agents.medical_common import supports_native_tools
from core import model_client as mc
from core import product_model as pm
from core.profile import ProfileManager
from core.profile_extract import extract_entry_profile
from core.schemas import BlackboardContext, UserHealthProfile

NC = "synthetic-nc-placeholder"
SCHOOL = "synthetic-school-placeholder"
MODEL = "gpt-6.3-astra"
MESSAGES = [{"role": "user", "content": "这是模拟问题"}]


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "ROOT", tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("VITACOUNCIL_LAUNCH_PROVIDER", raising=False)
    monkeypatch.delenv("VITACOUNCIL_DATA_DIR", raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "environment-should-not-win")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-placeholder")
    school = tmp_path / "Desktop"
    school.mkdir(parents=True)
    (tmp_path / "APIkey.txt").write_text(SCHOOL, encoding="utf-8")
    (school / "NCAPIkey.txt").write_text(NC, encoding="utf-8-sig")

    def select(provider="nc", effort="medium"):
        (tmp_path / "model.toml").write_text(
            f'provider = "{provider}"\nreasoning_effort = "{effort}"\n', encoding="utf-8")
        return pm.product_model()
    select()
    return select


def message(text):
    return {"type": "message", "role": "assistant", "id": "msg_1", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def call(cid, args='{"n":1}'):
    return {"type": "function_call", "name": "read_item", "arguments": args,
            "call_id": cid, "id": "fc_" + cid, "status": "completed"}


def reply(*items, status="completed", usage=True):
    data = {"object": "response", "id": "resp_1", "created_at": 1, "model": MODEL,
            "status": status, "output": list(items)}
    if usage:
        data["usage"] = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10,
                         "output_tokens_details": {"reasoning_tokens": 2},
                         "input_tokens_details": {"cached_tokens": 1}}
    return httpx.Response(200, json=data)


def manager(profile, handle):
    client = mc.OpenAISDKClient(profile.config(), transport=httpx.MockTransport(handle))
    return mc.ModelCallManager(client, timeout=37, max_retries=0, extract_profile=True)


@pytest.mark.parametrize("provider", ["nc", "ecnu"])
def test_local_server_warmup_never_probes_or_bills_provider(settings, monkeypatch, tmp_path, provider):
    from api.main import create_app

    settings(provider)
    seen = []
    monkeypatch.setattr(httpx.Client, "_transport_for_url",
                        lambda self, url: self._transport if url.host == "testserver" else
                        httpx.MockTransport(lambda req: seen.append(req) or reply(message("unexpected"))))
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as browser:
        assert browser.get("/api/workspace").json()["mode"] == "live"
    assert app.state.service.model_manager.client._sdk is not None
    assert not seen and not app.state.service.model_manager.records(None)


def test_providers_load_only_their_own_endpoint_and_credentials(settings, monkeypatch):
    nc = settings()
    school = settings("ecnu")
    assert (nc.model, nc.port, nc.base_url) == (MODEL, 8052, "https://ncncapi.top/v1")
    assert (school.model, school.port, school.base_url) == (
        "ecnu-max", 8152, "https://chat.ecnu.edu.cn/open/api/v1")
    assert nc.config().api_key == NC and school.config().api_key == SCHOOL
    assert nc.config().protocol == "responses" and school.config().protocol == "chat"
    assert school.config().reasoning_effort is None
    assert NC not in repr(nc.config()) and SCHOOL not in repr(school.config())
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "0")
    for profile, native in ((nc, True), (school, False)):
        with mc.install_manager(mc.ModelCallManager(config_loader=profile.config)):
            assert supports_native_tools() is native


@pytest.mark.parametrize("provider,effort", [("auto", "medium"), ("nc", "bad"), ("nc", "")])
def test_invalid_profile_fails_closed(settings, provider, effort):
    with pytest.raises(mc.ModelConfigError):
        settings(provider, effort)


@pytest.mark.parametrize("bad", [None, "", "bad\nnews", "not a key inside"])
def test_no_fallback_to_school_or_environment(settings, bad, caplog):
    nc = settings()
    path, = nc.key_files
    if bad is None:
        path.unlink()
    else:
        path.write_text(bad, encoding="utf-8")
    mgr = mc.ModelCallManager(config_loader=nc.config)
    with pytest.raises(mc.ModelConfigError, match="NC"):
        mgr.call(MESSAGES)
    assert not mgr.records(None)
    assert not any(x in caplog.text for x in [NC, SCHOOL, "unrelated-placeholder"])


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_workspace_effort_matches_real_sdk_request(settings, effort, monkeypatch):
    from api.main import create_app

    settings(effort=effort)
    seen = []

    def handle(request):
        seen.append(request)
        return reply(message("好"))

    monkeypatch.setattr(httpx.Client, "_transport_for_url",
                        lambda self, url: httpx.MockTransport(handle) if url.host == "ncncapi.top" else self._transport)
    app = create_app()
    with TestClient(app) as browser:
        response = browser.get("/api/workspace")
        assert response.json() == {"model": f"NC GPT-6.3 Astra · {pm.EFFORT_LABELS[effort]}推理",
                                   "mode": "live", "model_id": MODEL, "reasoning_effort": effort}
        assert not seen and NC not in response.text
        settings("ecnu")
        assert app.state.service.model_manager.call(MESSAGES) == "好"
        assert browser.get("/api/workspace").json()["model_id"] == MODEL
    request, = seen
    assert request.method == "POST" and str(request.url) == "https://ncncapi.top/v1/responses"
    assert request.headers["authorization"] == "Bearer " + NC
    body = json.loads(request.content)
    assert body["model"] == MODEL and body["reasoning"] == {"effort": effort}
    assert body["input"] == MESSAGES and body["store"] is False
    assert not {"messages", "response_format", "temperature", "previous_response_id"} & body.keys()


def test_profile_uses_responses_schema_and_does_not_trust_ungrounded_facts(settings):
    observed = []

    def handle(request):
        observed.append(json.loads(request.content))
        return reply(message(json.dumps({"facts": [
            {"path": "age", "value": 26, "quote": "26岁", "confidence": 1},
            {"path": "weight_kg", "value": 75, "quote": "75公斤", "confidence": 1}]})))

    m = manager(settings(), handle)
    profile = ProfileManager.start(UserHealthProfile(raw_text="我26岁"))
    extract_entry_profile(profile, model_manager=m, ledger=m.bind("entry"))
    body, = observed
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["schema"]["required"] == ["facts"]
    assert "response_format" not in body and body["instructions"].startswith("只读用户原话")
    assert profile.profile.age == 26 and profile.profile.weight_kg is None
    assert m.summarize("entry").total_tokens == 10


def test_shared_loop_pairs_calls_and_replays_opaque_reasoning_only_in_turn(settings, monkeypatch, caplog):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "0")
    monkeypatch.setenv("VITACOUNCIL_VERIFY_WIRE", "1")
    requests = []
    opaque = "synthetic-opaque-state"

    def handle(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return reply({"id": "rs_1", "type": "reasoning", "encrypted_content": opaque, "summary": []},
                         call("call_1"), call("call_2", '{"n":false}'))
        return reply(message("核对"), message("完成"))

    m = manager(settings(), handle)
    ran = []
    tools = [{"name": "read_item", "description": "查询", "parameters": {
        "type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}]
    history = [{"role": "user", "content": "之前的问题"}, {"role": "assistant", "content": "之前的答复"}]

    def execute(name, arguments):
        ran.append(arguments)
        return {"status": "found"}

    with mc.install_manager(m), m.activate("test"):
        text, trace, warnings = run_model_tool_loop(
            UserHealthProfile(raw_text="本轮问题"), BlackboardContext(),
            skill="synthetic", tools=tools, execute=execute, fallback="失败", history=history)
    assert text == "核对完成" and ran == [{"n": 1}]
    first, second = requests
    assert first["tools"] == [dict(tools[0], type="function", strict=False)]
    assert first["tool_choice"] == "auto" and first["input"][:2] == history
    assert first["include"] == ["reasoning.encrypted_content"]
    assert first["input"][-1] == {"role": "user", "content": "本轮问题"}
    assert "read_item" not in first["instructions"]
    replay = second["input"][len(first["input"]):]
    assert [r["type"] for r in replay] == [
        "reasoning", "function_call", "function_call", "function_call_output", "function_call_output"]
    assert replay[0]["encrypted_content"] == opaque
    assert [r["call_id"] for r in replay[1:]] == ["call_1", "call_2", "call_1", "call_2"]
    assert [json.loads(r["output"])["status"] for r in replay[-2:]] == ["found", "tool_error"]
    assert m.summarize("test").total_tokens == 20 and m.summarize("test").llm_calls == 2
    assert all(x not in caplog.text for x in (NC, opaque, "本轮问题", "之前的问题"))
    assert opaque not in repr((trace, warnings, m.records("test")))


@pytest.mark.parametrize("status", [400, 401, 307, 429, 502, "timeout"])
def test_failures_do_not_redirect_retry_leak_or_change_provider(settings, status, caplog):
    sent = []

    def handle(request):
        sent.append(request)
        if status == "timeout":
            raise httpx.ReadTimeout(NC, request=request)
        return httpx.Response(status, headers={"Location": "https://other.invalid/"},
                              json={"error": {"message": NC}})
    m = manager(settings(), handle)
    with pytest.raises(mc.ModelCallTimeout if status == "timeout" else mc.ModelCallError, match="NC") as exc:
        m.call_native(MESSAGES)
    assert len(sent) == 1 and sent[0].url.host == "ncncapi.top"
    assert sent[0].extensions["timeout"]["read"] == 37
    assert NC not in str(exc.value) + str(m.records(None)) + caplog.text
    assert not m.records(None)[0].ok and m.records(None)[0].total_tokens is None


@pytest.mark.parametrize("kind", ["incomplete", "empty", "duplicate", "no_call_id", "unsupported"])
def test_malformed_response_never_executes_tools(settings, kind):
    bad = {"incomplete": lambda: reply(call("call_1"), status="incomplete"),
           "empty": lambda: reply(), "duplicate": lambda: reply(call("c"), call("c")),
           "no_call_id": lambda: reply(call("")),
           "unsupported": lambda: reply({"type": "unexpected_output"})}
    m = manager(settings(), lambda req: bad[kind]())
    with pytest.raises(mc.ModelCallError):
        m.call_native(MESSAGES)


def test_school_remains_chat_completions_without_astra_options(settings):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "one", "model": "ecnu-max", "created": 0,
            "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "ok"}}]})
    m = manager(settings("ecnu"), handle)
    assert m.call(MESSAGES) == "ok"
    req, = seen
    assert req.headers["authorization"] == "Bearer " + SCHOOL
    assert str(req.url) == "https://chat.ecnu.edu.cn/open/api/v1/chat/completions"
    assert json.loads(req.content) == {"model": "ecnu-max", "temperature": 0, "messages": MESSAGES}


def routed_app(monkeypatch, handler):
    from api.main import create_app

    def transport(client, url):
        if url.host == "testserver":
            return client._transport
        assert url.host == "ncncapi.top" and url.path == "/v1/responses"
        return httpx.MockTransport(handler)

    monkeypatch.setattr(httpx.Client, "_transport_for_url", transport)
    return create_app()


def test_explicit_provider_mismatch_cannot_start_in_other_history(settings, monkeypatch):
    from api.main import create_app
    monkeypatch.setenv("VITACOUNCIL_LAUNCH_PROVIDER", "ecnu")
    with pytest.raises(mc.ModelConfigError, match="配置已变更"):
        create_app()


def test_missing_key_only_reports_public_setup_hint(settings, monkeypatch):
    nc = settings()
    nc.key_files[0].unlink()
    app = routed_app(monkeypatch, lambda r: pytest.fail("no key, no network"))
    with TestClient(app) as http:
        w = http.get("/api/workspace")
        assert w.json()["mode"] == "unconfigured" and "NC" in w.json()["model"]
        assert "Desktop" not in w.text and "APIkey" not in w.text


@pytest.mark.parametrize("path", ["turn", "run", "group"])
def test_explicit_nc_failure_without_campus_retry(settings, monkeypatch, caplog, path):
    requests = []

    def reject(req):
        requests.append(req)
        return httpx.Response(401, json={"error": {"message": NC}})

    app = routed_app(monkeypatch, reject)
    profile = {"raw_text": "简单说下怎么读体检报告。"}
    with TestClient(app) as http:
        if path == "group":
            sid = http.post("/api/chat/start", json={"profile": profile}).json()["session_id"]
            result = app.state.service.wait(sid, timeout=15)
            details = result.final_plan.summary_markdown
        else:
            response = http.post("/api/experts/risk_auditor/" + path,
                                 json={"profile": profile} if path == "turn" else profile)
            details = response.text
        assert "NC" in details and "未切换" in details
        assert requests and all(r.url.host == "ncncapi.top" for r in requests)
        assert NC not in details + caplog.text and SCHOOL not in details + caplog.text


def test_partial_extraction_failure_visible_in_successful_single_reply(settings, monkeypatch):
    def partial(req):
        if "text" in json.loads(req.content):
            return httpx.Response(400, json={"error": {"message": NC}})
        return reply(message("可以先整理检查日期、数值和单位。"))
    app = routed_app(monkeypatch, partial)
    with TestClient(app) as http:
        result = http.post("/api/experts/risk_auditor/turn",
                           json={"profile": {"raw_text": "请问怎么准备体检报告？"}})
        assert result.status_code == 200
        text = result.json()["result"]["chat_message"]
        assert "NC" in text and "400" in text and "未切换" in text and NC not in text


def test_history_rejects_missing_or_surplus_receipts_before_sending(settings):
    m = manager(settings(), lambda r: pytest.fail("bad history must never be forwarded"))
    pending = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "A", "type": "function", "function": {"name": "test", "arguments": "{}"}}]}
    unknown = {"role": "tool", "tool_call_id": "B", "content": "{}"}
    for broken in ([pending], [pending, unknown], [unknown], [pending, *MESSAGES]):
        with pytest.raises(mc.ModelCallError):
            m.call_native(MESSAGES + broken)
