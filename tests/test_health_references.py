"""Offline public-reference checks. HTTPX and the model transport are test doubles."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from agents import live_nutrition, live_risk, live_runtime
from core.artifacts import ArtifactSlot, artifact_scope
from core.risk_review import verified_risk
from core.schemas import BlackboardContext, ExpertId, UserHealthProfile
from tools import health_references as refs


SEARCH = "search_health_references"
CARE = "find_care_directory"
TOPIC = "balanced_diet"
_HTML = (
    "<html><head><title>文档</title></head><body>"
    "<p>甲 <b>乙</b> 丙</p><div class='trans p'>丁&amp;戊</div>"
    "<p>Unreviewed text and arbitrary page instructions</p></body></html>"
).encode()
_HTTP_CLIENT = httpx.Client


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Block accidental real calls, even when a test deliberately fails."""
    def reject(*args, **kwargs):
        pytest.fail("unexpected network/model call")
    monkeypatch.setattr(httpx, "Client", reject)
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)
    monkeypatch.setattr(live_runtime, "budgeted_call", reject)
    monkeypatch.setattr(live_runtime, "budgeted_native_call", reject)


@pytest.fixture
def reviewed(monkeypatch):
    # Synthetic paragraphs make tests independent of public websites and copyrighted prose.
    hashes = tuple(sha256(s.encode()).hexdigest() for s in ("甲乙丙", "丁&戊"))
    source = replace(refs.SOURCES[TOPIC], paragraphs=hashes, summary="本地已审阅的摘要")
    monkeypatch.setitem(refs.SOURCES, TOPIC, source)
    return source


def install_web(monkeypatch, body=_HTML, *, status=200, headers=None, error=None):
    requests = []

    def respond(request):
        requests.append(request)
        if error:
            raise error
        return httpx.Response(status, headers={"Content-Type": "text/html; charset=UTF-8", **(headers or {})},
                              stream=httpx.ByteStream(body))

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert kwargs.get("verify", True) is True and 0 < kwargs["timeout"] <= 4
        return _HTTP_CLIENT(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return requests


def lookup(topic=TOPIC):
    return refs.execute_reference_tool(SEARCH, {"topic": topic})


def tool(name, **arguments):
    return {"tool": name, "arguments": arguments}


def expert_turn(monkeypatch, role, calls, raw="仅用于离线测试的个人输入"):
    seen = []
    responses = iter([json.dumps({"tool_calls": calls}, ensure_ascii=False), "已说明可核实的范围。"])

    def complete(messages):
        seen.append(json.dumps(messages, ensure_ascii=False))
        return next(responses)

    monkeypatch.setattr(live_runtime, "budgeted_call", complete)
    profile = UserHealthProfile(raw_text=raw, age=35, plan_start_date="2026-12-21")
    context = BlackboardContext(memory_hints={"conversation_history": []})
    with artifact_scope(ArtifactSlot(role, "reference_test", 1, None)):
        if role == ExpertId.RISK_AUDITOR:
            result = live_risk.run(profile, context)
            audit = result.structured_artifact.assessment_metadata
        else:
            result = live_nutrition.Nutritionist().run(profile, context)
            audit = result.structured_artifact.planning_audit
    return result, audit, seen


def test_entire_catalog_has_exact_https_hosts_and_recheckable_locators():
    assert len({source.id for source in refs.SOURCES.values()}) == len(refs.SOURCES)
    for source in refs.SOURCES.values():
        url = urlsplit(source.url)
        assert url.scheme == "https" and url.netloc in refs.TRUSTED_HOSTS
        assert not url.query and not url.fragment
        assert source.organization and source.title and source.locator and source.scope and source.summary
        assert source.paragraphs and all(len(bytes.fromhex(digest)) == 32 for digest in source.paragraphs)
    assert len({entry["id"] for entry in refs.DIRECTORIES}) == len(refs.DIRECTORIES)
    for entry in refs.DIRECTORIES:
        url = urlsplit(entry["url"])
        assert url.scheme == "https" and url.netloc in refs.TRUSTED_HOSTS
        assert entry["steps"] and entry["organization"] and entry["scope"]


def test_shared_tools_are_read_only_and_do_not_ship_personal_text(monkeypatch, reviewed):
    requests = install_web(monkeypatch)
    profile = UserHealthProfile(raw_text="SYNTHETIC_USER_PROFILE", plan_start_date="2026-12-21")
    plan = live_nutrition._empty_artifact(profile)
    before = plan.model_dump()
    result, after = live_nutrition.execute_tool(
        SEARCH, {"topic": TOPIC}, profile, plan, blackboard_context=BlackboardContext())
    assert result["status"] == "verified" and after.model_dump() == before
    assert result["health_references"][0]["summary"] == reviewed.summary
    assert "Unreviewed" not in json.dumps(result)
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET" and str(request.url) == reviewed.url and request.content == b""
    assert not {"authorization", "cookie", "referer"}.intersection(request.headers)
    assert request.headers["accept-encoding"] == "identity"
    assert "SYNTHETIC_USER_PROFILE" not in str(request.headers)


@pytest.mark.parametrize("name,args", [
    (SEARCH, {}), (SEARCH, {"topic": []}), (SEARCH, {"topic": "未收录主题"}),
    (SEARCH, {"topic": TOPIC, "query": "用户原话"}), (SEARCH, {"topic": "https://example.org"}),
    (CARE, {"region": "详细地址"}), (CARE, {"region": "全国", "name": "姓名"}),
])
def test_strict_allowlist_before_and_after_tool_validation(name, args):
    with pytest.raises(ValueError):
        refs.execute_reference_tool(name, args)
    with pytest.raises(live_runtime.ToolEnvelopeError):
        live_runtime.validate_tool_arguments(name, args, live_risk.tool_definitions())


@pytest.mark.parametrize("url", [
    "https://example.org/article", "http://wjw.fujian.gov.cn/article",
    "https://wjw.fujian.gov.cn/article?query=extra",
])
def test_catalog_configuration_error_never_triggers_fetch(monkeypatch, reviewed, url):
    monkeypatch.setitem(refs.SOURCES, TOPIC, replace(reviewed, url=url))
    result = lookup()
    assert result["status"] == "unavailable" and url not in str(result)


@pytest.mark.parametrize("body", [
    "<p>甲乙丙</p>",
    "<p>甲乙丙</p><p>修改过的丁&amp;戊</p>",
    "<p>甲乙丙</p><script><p>丁&amp;戊</p></script>",
    "<p>甲乙丙</p><div hidden><p>丁&amp;戊</p></div>",
    "<p>甲乙丙</p><p style='display: none'>丁&amp;戊</p>",
    "<p>甲乙丙</p><template><p>丁&amp;戊</p></template>",
])
def test_partial_changed_or_hidden_text_cannot_verify(monkeypatch, reviewed, body):
    install_web(monkeypatch, body.encode())
    row = lookup()["health_references"][0]
    assert row["status"] == "changed" and row["summary"] == ""
    assert row["url"] == reviewed.url and reviewed.summary not in str(row)


@pytest.mark.parametrize("response", [
    {"status": 302, "headers": {"Location": "https://example.org"}},
    {"status": 503}, {"headers": {"Content-Type": "application/pdf"}},
    {"headers": {"Content-Length": str(refs._MAX_BYTES + 1)}},
    {"headers": {"Content-Length": "8"}}, {"headers": {"Content-Encoding": "gzip"}},
    {"body": _HTML + b" " * refs._MAX_BYTES}, {"body": b"\xff"}, {"body": b""},
    {"error": httpx.ReadTimeout("private diagnostic details")},
])
def test_unavailable_never_sends_summary_or_retries(monkeypatch, reviewed, response):
    requests = install_web(monkeypatch, **response)
    data = lookup()
    assert len(requests) == 1 and data["status"] == "unavailable"
    assert data["health_references"][0]["summary"] == ""
    assert "private diagnostic" not in str(data)


def test_wall_deadline_includes_wait_before_response(monkeypatch, reviewed):
    release = Event()

    def delayed(*_):
        release.wait(3)
        return "verified"

    monkeypatch.setattr(refs, "_check_page", delayed)
    monkeypatch.setattr(refs, "_DEADLINE_SECONDS", 0.05)
    started = monotonic()
    try:
        result = lookup()
        assert result["status"] == "unavailable" and monotonic() - started < 1
    finally:
        release.set()


def test_turn_budget_deduplicates_and_does_not_leak_across_users(monkeypatch, reviewed):
    requests = install_web(monkeypatch)
    with refs.reference_session():
        initial = lookup()
        assert initial == lookup()
        assert lookup("glucose")["status"] == "changed"
        assert lookup("blood_pressure")["status"] == "limited"
        assert len(requests) == 2
    with refs.reference_session():
        assert lookup()["status"] == "verified"
        assert len(requests) == 3


def test_directories_only_return_selected_region_and_national_verification_links():
    calls = []
    for region in ["北京", "上海", "全国"]:
        result = refs.execute_reference_tool(CARE, {"region": region})
        calls.append({"kind": "tool_call", "tool": CARE, "result": result})
        rows = refs.reference_metadata(calls)["care_navigation"]
        assert {r["region"] for r in rows} == {"全国", region}
        assert {"cn_hospital", "cn_doctor"}.issubset(r["id"] for r in rows)
        assert all(r["status"] == "directory" for r in rows)
        assert not any({"distance", "appointment_id", "availability", "doctor_name"} & r.keys() for r in rows)
    assert refs.reference_metadata([]) == {"health_references": [], "care_navigation": []}


@pytest.mark.parametrize("role", [ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST])
def test_model_tool_loop_passes_only_reviewed_receipts_and_never_creates_clinical_facts(
        monkeypatch, reviewed, role):
    requests = install_web(monkeypatch)
    calls = [tool(SEARCH, topic=TOPIC)]
    if role == ExpertId.RISK_AUDITOR:
        calls.append(tool(CARE, region="上海"))
    result, audit, seen = expert_turn(monkeypatch, role, calls)
    assert len(requests) == 1 and len(seen) == 2
    assert reviewed.summary in seen[-1] and "Unreviewed" not in seen[-1]
    row, = audit["health_references"]
    assert row["status"] == "verified" and row["url"] == reviewed.url
    assert datetime.fromisoformat(row["checked_at"]).tzinfo is not None
    assert not result.evidences and not result.judgments
    if role == ExpertId.RISK_AUDITOR:
        assert audit["care_navigation"] and not audit["restrictions"]
    else:
        assert not audit["care_navigation"] and CARE not in seen[0]
        assert all(not day.meals for day in result.structured_artifact.daily_plans.values())


def test_web_failure_keeps_local_observation_and_diet_restrictions(monkeypatch):
    install_web(monkeypatch, status=503)
    raw = "空腹血尿酸468 umol/L"
    calls = [tool(SEARCH, topic="uric_acid"), tool("validate_health_observations", observations=[{
        "domain": "uric_acid", "quote": raw, "subject": "self", "polarity": "present",
        "timing": "current", "value": 468, "unit": "umol/L", "measurement": "fasting",
    }])]
    result, audit, _ = expert_turn(monkeypatch, ExpertId.RISK_AUDITOR, calls, raw)
    assert audit["health_references"][0]["status"] == "unavailable"
    assert audit["restrictions"] and "HIGH_URIC_ACID" in result.structured_artifact.risk_flags
    assert all(not evidence.source_ref.startswith("https://") for evidence in result.evidences)


@pytest.mark.parametrize("topic", ["anemia", "dizziness", "hypoglycemia"])
@pytest.mark.parametrize("role", [ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST])
def test_symptom_resources_are_read_only_for_both_experts(monkeypatch, reviewed, topic, role):
    source = replace(refs.SOURCES[topic], paragraphs=reviewed.paragraphs)
    monkeypatch.setitem(refs.SOURCES, topic, source)
    requests = install_web(monkeypatch)
    result, audit, seen = expert_turn(monkeypatch, role, [tool(SEARCH, topic=topic)])
    row, = audit["health_references"]
    assert row["status"] == "verified" and row["topic"] == topic
    assert source.summary in seen[-1] and source.scope in seen[-1]
    assert len(requests) == 1 and str(requests[0].url) == source.url
    assert not result.judgments and not result.evidences
    if role == ExpertId.RISK_AUDITOR:
        assert not audit["confirmed_findings"] and not result.structured_artifact.risk_flags
        assert not result.structured_artifact.contraindicated_movements
    else:
        assert not any(day.meals for day in result.structured_artifact.daily_plans.values())


@pytest.mark.parametrize("status", ["verified", "changed", "unavailable"])
def test_public_screening_reference_cannot_fill_a_personal_lab_gap(monkeypatch, reviewed, status):
    source = replace(refs.SOURCES["anemia"], paragraphs=reviewed.paragraphs)
    monkeypatch.setitem(refs.SOURCES, "anemia", source)
    requests = install_web(monkeypatch, body=b"<p>edited</p>" if status == "changed" else _HTML,
                           status=503 if status == "unavailable" else 200)
    raw = "合成资料未提供血红蛋白结果，想了解贫血筛查。"
    follow_up = "请与医生核实检查资料。"
    calls = [tool(SEARCH, topic="anemia"), tool("report_boundary_signals", signals=[{
        "kind": "missing_critical_lab", "quote": raw, "domain": "anemia", "follow_up": follow_up,
    }])]
    result, audit, _ = expert_turn(monkeypatch, ExpertId.RISK_AUDITOR, calls, raw)
    row, = audit["health_references"]
    assert row["status"] == status and row["summary"] == (source.summary if status == "verified" else "")
    assert len(requests) == 1 and requests[0].content == b"" and not requests[0].url.query
    assert [signal.code for signal in result.conflicts] == ["MISSING_CRITICAL_LAB"]
    assert not result.structured_artifact.risk_flags and not audit["confirmed_findings"]
    assert result.structured_artifact.uncertainty_clinic_list == [follow_up]
    assert [item.source_type for item in result.evidences] == ["USER_INPUT", "TOOL_CALC"]
    assert json.loads(result.evidences[1].snippet)["rule_id"] is None
    profile = UserHealthProfile(raw_text=raw, age=35, plan_start_date="2026-12-21")
    assert verified_risk(profile, result, frozenset())


def test_native_tool_result_goes_back_to_model_as_reviewed_data_only(monkeypatch, reviewed):
    requests = install_web(monkeypatch)
    calls = [{"id": "ref-1", "type": "function", "function": {
        "name": SEARCH, "arguments": json.dumps({"topic": TOPIC})}}]
    replies = iter([SimpleNamespace(tool_calls=calls, content=""),
                    SimpleNamespace(tool_calls=[], content="资料核验完成。")])
    seen = []

    def native(messages, *, tools, tool_choice):
        assert tool_choice == "auto" and any(item["function"]["name"] == SEARCH for item in tools)
        seen.append(dict(messages[-1]))
        return next(replies)

    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: True)
    monkeypatch.setattr(live_runtime, "budgeted_native_call", native)
    with artifact_scope(ArtifactSlot(ExpertId.RISK_AUDITOR, "reference_native", 1, None)):
        result = live_risk.run(UserHealthProfile(raw_text="合成资料查询。"), BlackboardContext())
    assert len(requests) == 1 and len(seen) == 2
    assert seen[-1]["role"] == "tool" and seen[-1]["tool_call_id"] == "ref-1"
    assert reviewed.summary in seen[-1]["content"] and "Unreviewed" not in seen[-1]["content"]
    assert result.structured_artifact.assessment_metadata["health_references"][0]["status"] == "verified"


def test_only_actual_tool_receipts_publish_links(monkeypatch, reviewed):
    install_web(monkeypatch)
    data = lookup()
    forged = dict(data["health_references"][0], url="https://example.org")
    text = dict(data["health_references"][0], summary="not part of the reviewed receipt")
    trace = [{"kind": "answer", "tool": SEARCH, "result": data},
             {"kind": "tool_call", "tool": "other", "result": data},
             {"kind": "tool_call", "tool": SEARCH, "result": {**data, "health_references": [forged, text]}}]
    assert refs.reference_metadata(trace)["health_references"] == []
    trace.extend([{"kind": "tool_call", "tool": SEARCH, "result": data}] * 2)
    assert refs.reference_metadata(trace)["health_references"] == data["health_references"]


@pytest.mark.parametrize("role", [ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST])
def test_urgent_safety_precedes_web_and_routine_directory(monkeypatch, role):
    calls = [tool(SEARCH, topic=TOPIC)]
    if role == ExpertId.RISK_AUDITOR:
        calls.append(tool(CARE, region="北京"))
    raw = "我突然持续胸口痛，喘不过气。"
    result, audit, seen = expert_turn(monkeypatch, role, calls, raw)
    assert not audit["health_references"] and not audit["care_navigation"]
    if role == ExpertId.RISK_AUDITOR:
        assert not seen and audit["mode"] == "safety_check" and audit["reason"] == "red_flag"
        assert result.structured_artifact.redlines
        assert result.chat_message.startswith("需要优先注意")
        profile = UserHealthProfile(raw_text=raw, age=35, plan_start_date="2026-12-21")
        assert verified_risk(profile, result, frozenset())
    else:
        assert "safety_priority" in seen[-1]


def test_urgent_review_without_emergency_still_blocks_routine_navigation(monkeypatch):
    calls = [tool(SEARCH, topic="ankle"), tool(CARE, region="全国")]
    result, audit, seen = expert_turn(monkeypatch, ExpertId.RISK_AUDITOR, calls, "脚踝扭伤后现在无法负重。")
    assert "safety_priority" in seen[-1] and result.structured_artifact.redlines
    assert not audit["health_references"] and not audit["care_navigation"]


@pytest.mark.parametrize("age,unit,expected", [
    (None, "umol/L", None), (17, "umol/L", None), (18, "µmol/L", "HIGH_URIC_ACID"),
    (29, None, None), (29, "μmol/L", "HIGH_URIC_ACID"),
])
def test_verified_source_cannot_supply_missing_age_or_units(monkeypatch, reviewed, age, unit, expected):
    install_web(monkeypatch)
    monkeypatch.setitem(refs.SOURCES, "uric_acid",
                        replace(refs.SOURCES["uric_acid"], paragraphs=reviewed.paragraphs))
    raw = "本次血尿酸 463" + (" " + unit if unit else "")
    profile = UserHealthProfile(raw_text=raw, age=age)
    calls = [tool(SEARCH, topic="uric_acid"), tool("validate_health_observations", observations=[{
        "domain": "uric_acid", "quote": raw, "subject": "self", "polarity": "present",
        "timing": "current", "value": 463, "unit": unit,
    }])]
    replies = iter([json.dumps({"tool_calls": calls}, ensure_ascii=False), "需要结合原始报告核实。"])
    monkeypatch.setattr(live_runtime, "budgeted_call", lambda messages: next(replies))
    with artifact_scope(ArtifactSlot(ExpertId.RISK_AUDITOR, "reference_urate", 1, None)):
        result = live_risk.run(profile, BlackboardContext())
    audit = result.structured_artifact.assessment_metadata
    assert audit["health_references"][0]["status"] == "verified"
    assert result.structured_artifact.risk_flags == ([expected] if expected else [])
    assert bool(audit["restrictions"]) == bool(expected)
    if age is not None and age < 18:
        assert not audit["confirmed_findings"] and any("未成年" in warning for warning in audit["warnings"])
        return
    assert verified_risk(profile, result, frozenset())
    finding, = audit["confirmed_findings"]
    assert finding["conditional"] == (expected is None)
    if age is None:
        assert "年龄" in finding["clinic"][0] and "单位" not in finding["clinic"][0]
    if unit is None:
        assert "单位" in finding["clinic"][0] and "年龄" not in finding["clinic"][0]
