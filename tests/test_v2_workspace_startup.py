"""Offline cold workspace check. No credentials, network or user history."""
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from core import model_client as mc
from tests.test_workspace_api import api, _private


def test_workspace_opens_without_loading_the_model_and_concurrent_first_calls_share_one_client(
        api, monkeypatch, tmp_path):
    import httpx
    import openai

    config = mc.ModelConfig("offline-placeholder", "https://test.invalid/v1", "ecnu-max")
    from core.product_model import ProductModel
    monkeypatch.setattr(ProductModel, "config", lambda self: config)
    builds = []
    exchanges = []

    def respond(request):
        exchanges.append(request.url.path)
        return httpx.Response(200, json={
            "id": "offline", "model": "test", "created": 1, "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })

    real = openai.OpenAI

    def build(**kwargs):
        builds.append(kwargs["max_retries"])
        return real(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", build)
    app = api.create_app(data_dir=tmp_path)
    with TestClient(app) as browser:
        model = app.state.service.model_manager
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: _private(browser.get("/api/workspace")).json(), range(3)))
            assert results == [{"model": "ECNU-MAX", "mode": "live", "history": "local"}] * 3
            assert model.supports_native_tools and not builds
            client = mc.OpenAISDKClient(config, transport=httpx.MockTransport(respond))
            calls = list(pool.map(lambda _: client.complete([{"role": "user", "content": "test"}], timeout=3), range(3)))
            assert [c.content for c in calls] == ["ok"] * 3
            assert builds == [0] and exchanges == ["/v1/chat/completions"] * 3
