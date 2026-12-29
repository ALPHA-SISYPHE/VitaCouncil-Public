import json

import httpx
import pytest

from core.model_client import ModelConfig
from core.native_probe import probe
from core.schemas import UserHealthProfile
from core.risk_review import verified_risk
from core.verification import _matches_input
from tests.test_review_alignment import service


@pytest.mark.parametrize("bad", [False, True])
def test_native_round_trip(bad):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert request.extensions["timeout"]["read"] == 120
        if len(requests) == 1:
            message = {"role": "assistant", "tool_calls": [{"id": "call1", "type": "function",
                       "function": {"name": "get_probe_code", "arguments": "not-json" if bad else "{}"}}]}
        else:
            tool = payload["messages"][-1]
            assert tool["role"] == "tool" and tool["tool_call_id"] == "call1"
            message = {"role": "assistant", "content": tool["content"]}
        return httpx.Response(200, json={
            "id": "probe", "created": 0, "model": "offline", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}})

    report = probe(ModelConfig("offline", "https://example.invalid/v1", "offline"),
                   transport=httpx.MockTransport(handler))
    assert report["passed"] is not bad
    assert report["usage"]["llm_calls"] == len(requests) == (1 if bad else 2)
    assert report["usage"]["total_tokens"] == len(requests) * 14


def test_new_utterance_quote_is_bound_to_its_index():
    text = "昨天左脚踝扭伤仍痛"
    p = UserHealthProfile(raw_text="核对一下运动限制", constraints=[text])
    obs = dict(domain="ankle", quote=text, source_index=1, subject="self", polarity="present", timing="current")
    svc = service([dict(tool="validate_health_observations", arguments=dict(observations=[obs])), "核对完毕"])
    risk = svc.run_single_expert("risk_auditor", p)
    assert verified_risk(p, risk, frozenset({"constraints"}))
    ev = next(e for e in risk.evidences if e.source_type == "USER_INPUT")
    assert ev.source_ref == "profile.constraints.0" and _matches_input(ev, p)
    for ref in ("conversation.user_input[1]", "conversation.user_input#1", "profile.constraints#0"):
        assert _matches_input(ev.model_copy(update={"source_ref": ref, "snippet": text}), p)
    assert not _matches_input(ev.model_copy(update={"source_ref": "profile.constraints#1", "snippet": text}), p)
    ev.source_ref = "conversation.user_input[0]"
    assert not _matches_input(ev, p) and not verified_risk(p, risk, frozenset({"constraints"}))


def test_new_missing_lab_signal_has_a_current_source():
    text = "没有做过血糖检查"
    p = UserHealthProfile(raw_text="请帮我核对", constraints=[text])
    signal = dict(kind="missing_critical_lab", quote=text, source_index=1, follow_up="请核对原始检验资料。")
    svc = service([dict(tool="report_boundary_signals", arguments=dict(signals=[signal])), "请核实"])
    risk = svc.run_single_expert("risk_auditor", p)
    assert risk.structured_artifact.uncertainty_clinic_list
    assert verified_risk(p, risk, frozenset({"constraints"}))
    assert not verified_risk(p.model_copy(update={"constraints": []}), risk, frozenset({"constraints"}))
    assert not verified_risk(p, risk, frozenset({"labs"}))
