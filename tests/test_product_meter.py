"""No network or credentials. Exercise the local acceptance harness via a stub transport."""
import json
from types import SimpleNamespace as NS

import httpx
import pytest

from eval.product_upgrade.live_preview import (
    ENDPOINT, MAX_OUTPUT, MeasuredTransport, build_app, publication_counts,
)


def request(**extra):
    return httpx.Request("POST", ENDPOINT + "/chat/completions",
                         json={"model": "ecnu-max", "messages": [{"content": "private-fixture"}], **extra})


def response(**extra):
    return httpx.Response(200, json={"usage": {"prompt_tokens": 23, "completion_tokens": 7},
                                     "model": "deepseek-flash", "content": "private-fixture", **extra})


def test_only_numbers_and_public_model_labels_in_log_and_response_is_preserved(capsys):
    seen = []

    def upstream(req):
        seen.append(json.loads(req.content))
        return response(model="ecnu-private-fixture")

    meter = MeasuredTransport(httpx.MockTransport(upstream), calls=1)
    result = meter.handle_request(request(response_format={"type": "json_object"}))
    result.read()
    assert result.json()["content"] == "private-fixture"
    assert seen[0]["max_tokens"] == MAX_OUTPUT
    assert meter.rows[0]["profile"] is True and meter.used == 30
    assert meter.rows[0]["response_model"] == "unreported_or_other"
    assert "private-fixture" not in capsys.readouterr().out + json.dumps(meter.rows)
    with pytest.raises(httpx.RequestError):
        meter.handle_request(request())
    assert len(seen) == 1


@pytest.mark.parametrize("status", [401, 429, 503, 200])
def test_meter_halts_on_failure_or_unreported_usage(status):
    meter = MeasuredTransport(httpx.MockTransport(lambda _: httpx.Response(status, json={})))
    assert meter.handle_request(request()).status_code == status
    assert meter.stopped and meter.used == 0
    with pytest.raises(httpx.RequestError):
        meter.handle_request(request())
    assert len(meter.rows) == 1


@pytest.mark.parametrize("extra", [{"model": "other"}, {"stream": True}, {"tools": [{"type": "function"}]}])
def test_unintended_model_or_mode_never_reaches_transport(extra):
    meter = MeasuredTransport(httpx.MockTransport(lambda _: pytest.fail("unexpected outbound request")))
    with pytest.raises(httpx.RequestError):
        meter.handle_request(request(**extra))
    assert not meter.rows


def test_measurement_never_sends_to_another_url_or_over_budget():
    meter = MeasuredTransport(httpx.MockTransport(lambda _: pytest.fail("sent")), tokens=10)
    with pytest.raises(httpx.RequestError, match="endpoint"):
        meter.handle_request(httpx.Request("POST", "https://example.org/"))
    with pytest.raises(httpx.RequestError, match="budget"):
        meter.handle_request(request())
    assert meter.stopped and not meter.rows


def test_network_failure_does_not_echo_raw_body_or_exception(capsys):
    def fail(req):
        raise httpx.ReadTimeout("private-fixture", request=req)

    meter = MeasuredTransport(httpx.MockTransport(fail))
    with pytest.raises(httpx.RequestError, match="unavailable") as err:
        meter.handle_request(request())
    assert meter.stopped and meter.rows[0]["error_type"] == "ReadTimeout"
    assert "private-fixture" not in (str(err.value) + capsys.readouterr().out + str(meter.rows))


def test_measurement_server_requires_explicit_enable_and_text_channel(monkeypatch):
    monkeypatch.delenv("VITA_MEASURE_ECNU", raising=False)
    with pytest.raises(RuntimeError, match="opt-in"):
        build_app()
    monkeypatch.setenv("VITA_MEASURE_ECNU", "1")
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", " TrUE ")
    with pytest.raises(RuntimeError, match="text channel"):
        build_app()


def test_counts_compare_published_slots_and_never_leak_content():
    def plan(last):
        row = NS(meals=[NS(foods=["private-fixture"]), NS(foods=["b"]), last])
        return NS(meal_plan=NS(daily_plans={"day": row}), exercise_and_schedule=NS(exercise_sessions=["w"]))

    states = {
        "first": NS(final_plan=plan(NS(foods=["c"]))),
        "second": NS(final_plan=plan(NS(foods=["未安排餐位"], meal_kcal=None, cost_rmb=None)),
                     parent_session_id="first"),
    }
    service = NS(store=NS(all_sessions=lambda: list(states)), get_trace=states.__getitem__)
    summary = publication_counts(service)
    assert summary[1] == dict(follow_up=True, meals=3, days=1, unchanged_meals=2, blank_slots=1,
                              unknown_blanks=1, workouts=1, workouts_retained=True)
    assert "private-fixture" not in json.dumps(summary)
