"""Shared A regression for the real urllib timeout, without network access."""

import io

import pytest

from core import model_client as mc


@pytest.mark.parametrize(("explicit", "expected"), [(None, 120.0), (45, 45.0)])
def test_http_request_timeout_default_and_override(monkeypatch, explicit, expected):
    monkeypatch.delenv("VITACOUNCIL_MODEL_TIMEOUT_SECONDS", raising=False)
    observed = []

    class OfflineOpener:
        def open(self, request, *, timeout):
            observed.append(timeout)
            return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}],'
                              b'"usage":{"prompt_tokens":2,"completion_tokens":3}}')

    monkeypatch.setattr(mc.urllib.request, "build_opener", lambda *_: OfflineOpener())
    client = mc.OpenAICompatibleClient(mc.ModelConfig("dummy", "https://offline.invalid", "offline"))
    kwargs = {} if explicit is None else {"timeout": explicit}
    manager = mc.ModelCallManager(client, **kwargs)
    with mc.install_manager(manager), manager.activate("timeout-case"):
        assert mc.call_model([{"role": "user", "content": "offline"}]) == "ok"
    assert observed == [expected]
    assert manager.max_retries == 2
    usage = manager.summarize("timeout-case")
    assert (usage.llm_calls, usage.total_tokens) == (1, 5)
