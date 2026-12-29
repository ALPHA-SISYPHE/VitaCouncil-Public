"""A10 opening profile regression cases. All model clients are offline doubles."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Event

import pytest

from core import model_client
from core.model_client import ChatCompletion, ModelCallManager
from core.profile import ProfileManager
from core.profile_extract import extract_entry_profile
from core import profile_extract as opening_extraction
from core.schemas import ProfilePatch, SessionSnapshot, UserHealthProfile
from core.service import EngineService, InlineRunner

TODAY = date(2026, 12, 21)


def verify_entry_provenance(profile):
    return opening_extraction.verify_entry_provenance(profile)


def proposal(path, value, quote, confidence=0.99):
    return dict(path=path, value=value, quote=quote, confidence=confidence)


def response(facts=(), candidates=(), uncertainties=()):
    return json.dumps(dict(facts=list(facts), candidates=list(candidates), uncertainties=list(uncertainties)),
                      ensure_ascii=False)


class Client:
    model = "offline-profile-double"

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = []

    def complete(self, messages, *, timeout):
        self.calls.append(copy.deepcopy(messages))
        script = self.scripts.pop(0)
        if callable(script):
            script = script(messages)
        if isinstance(script, Exception):
            raise script
        return ChatCompletion(script, 11, 7) if isinstance(script, str) else script


def manager_for(profile, sid="s-profile"):
    return ProfileManager.start(profile, today=TODAY)


class State:
    def __init__(self, sid):
        self.session_id = sid
        self.entry_profile = {}
        self.evidences = []
        self.terminal = False


class Registrar:
    """Readonly expert double; each delivered profile is a copy to avoid hidden mutations."""

    def __init__(self):
        self.profiles = []

    def invoke(self, expert_id, profile, blackboard_context):
        self.profiles.append(profile.model_copy(deep=True))
        if expert_id != "risk_auditor":
            raise ValueError("continue with partial experts")
        from core.artifacts import build_expert_result
        from core.schemas import EvidenceItem, RiskArtifact
        return build_expert_result(expert_id, RiskArtifact(), "offline boundary",
                                   evidences=[EvidenceItem(evidence_id="offline", source_type="USER_INPUT",
                                                           source_ref="profile.raw_text", snippet=profile.raw_text,
                                                           created_by=expert_id, verification_status="VERIFIED")])


def default_manager(client, *, retries=1):
    return ModelCallManager(client, extract_profile=True, max_retries=retries, retry_backoff=0, sleep=lambda _: None)


def test_no_model_for_empty_or_unconfigured(monkeypatch):
    for name in model_client.MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    manager = ProfileManager.start(UserHealthProfile(raw_text="没有可读的内容", daily_budget_rmb=0), today=TODAY)
    manager.profile = manager.profile.model_copy(update={"raw_text": " \t\n"})
    before = manager.profile.model_copy(deep=True)
    state = State("s-offline")
    mgr = ModelCallManager()
    assert extract_entry_profile(manager, model_manager=mgr, ledger=mgr.bind(state.session_id), state=state) is False
    assert mgr.records(state.session_id) == [] and manager.profile == before


@pytest.mark.parametrize("explicit, value", [
    ({"daily_budget_rmb": 0}, 0), ({"goals": []}, []),
])
def test_explicit_zero_or_empty_kept_when_model_cannot_fill(explicit, value):
    p = ProfileManager.start(UserHealthProfile(raw_text="预算0元，少油清淡，没有目标", **explicit), today=TODAY)
    state = State("s-zero")
    client = Client(response([proposal("age", 29, "少油清淡")]))
    manager = default_manager(client)
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    field = next(iter(explicit))
    assert getattr(p.profile, field) == value
    if value != []:
        assert p.facts.get(field) == value
    assert "raw_text" in p.profile.model_fields_set
    assert verify_entry_provenance(p.profile)["paths"][field]["status"] in {"VERIFIED", "INVALID"}


def test_form_precedence_not_a_default_and_first_claim_wins():
    raw = "我23岁，男，175厘米；身高190厘米；每天饮食预算改为30元；不吃辣"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw, daily_budget_rmb=20, sex="other"), today=TODAY)
    state = State("s-conflict")
    client = Client(response([proposal("daily_budget_rmb", 55, "饮食预算"), proposal("age", 23, "我23岁"),
                              proposal("height_cm", 190, "身高190厘米"), proposal("dietary_preferences", ["不吃辣"], "不吃辣")]))
    manager = default_manager(client)
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    # If a form/default leak causes a whole extraction to abort, report individual missing leaves.
    assert (p.profile.age, p.profile.daily_budget_rmb, p.profile.sex) == (23, 20, "other")
    assert p.profile.height_cm == 190 and p.profile.daily_budget_rmb != 30
    assert p.profile.dietary_preferences == ["不吃辣"]
    assert p.profile.plan_start_date == TODAY.isoformat()
    assert "plan_start_date" not in p.facts
    assert "user_id" not in p.facts
    assert p.facts.get("dietary_preferences") == ["不吃辣"]
    assert all(ev.snippet in raw for ev in state.evidences)


@pytest.mark.parametrize("bad", [
    proposal("daily_budget_rmb", 495, "体检495元"),
    proposal("daily_budget_rmb", 29, "29岁"),
    proposal("daily_budget_rmb", 56, "体重56公斤"),
    proposal("daily_budget_rmb", 7.1, "空腹血糖7.1 mmol/L"),
    proposal("daily_budget_rmb", 100, "炸鸡100大卡"),
    proposal("daily_budget_rmb", 30, "外界传闻30元"),
    proposal("daily_budget_rmb", 30, "餐厅30元不限预算"),
])
def test_budget_words_are_not_accepted_when_quote_is_unrelated(bad):
    raw = f"体检495元；体重56公斤；29岁；空腹血糖7.1 mmol/L；炸鸡100大卡；外界传闻30元；餐厅30元不限预算"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    state = State("s-number")
    client = Client(response([bad, proposal("age", 29, "29岁")]))
    manager = default_manager(client)
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    assert p.profile.daily_budget_rmb is None
    assert p.profile.age == 29
    verified = verify_entry_provenance(p.profile)
    assert "daily_budget_rmb" not in verified["accepted_paths"]


@pytest.mark.parametrize("good", [
    proposal("daily_budget_rmb", 45, "每日饮食预算45元"),
    proposal("daily_budget_rmb", 0, "每天饮食预算0元"),
    proposal("age", 60, "我60岁"),
    proposal("height_cm", 175, "我身高175厘米"),
    proposal("weight_kg", 64.5, "体重64.5公斤"),
    proposal("sex", "female", "我是女性"),
    proposal("sleep_window", "23:00-07:00", "晚上23:00到次日07:00睡"),
])
def test_objective_facts_validate(good):
    raw = "每日饮食预算45元；我60岁、我身高175厘米、体重64.5公斤，我是女性；晚上23:00到次日07:00睡"
    if good["path"] == "daily_budget_rmb":
        raw = good["quote"]
    p = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    client = Client(response([good]))
    manager = default_manager(client)
    state = State("s-valid")
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    assert getattr(p.profile, good["path"]) == good["value"]
    assert good["path"] in verify_entry_provenance(p.profile)["accepted_paths"]


def test_typed_lab_kept_and_wrong_dose_or_diagnosis_rejected():
    raw = "检验尿酸510 μmol/L，参考范围208–428；药品列表示布洛芬；止痛药布洛芬100mg每天一次；我怀疑高尿酸，没确诊；我膝盖痛"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    state = State("s-lab")
    client = Client(response([
        proposal("labs", [dict(name="尿酸", value=510, unit="μmol/L", reference_range="208–428")], "检验尿酸510 μmol/L，参考范围208–428"),
        proposal("health_flags", ["HIGH_URIC_ACID"], "我怀疑高尿酸，没确诊"),
        proposal("health_flags", ["KNEE_INJURY"], "我膝盖痛"),
        proposal("medications", ["布洛芬"], "药品列表示布洛芬"),
        proposal("daily_budget_rmb", 510, "检验尿酸510 μmol/L，参考范围208–428"),
    ], [dict(path="health_flags", value=["HIGH_URIC_ACID"], quote="我怀疑高尿酸，没确诊", reason="用户猜疑")]))
    manager = default_manager(client)
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    assert p.profile.labs[0].value == 510 and p.profile.labs[0].unit == "μmol/L"
    assert p.profile.health_flags == [] and p.profile.medications == ["布洛芬"]
    assert p.profile.daily_budget_rmb is None
    trace = p.profile.model_extra["entry_provenance"]
    assert any(c.get("path") == "health_flags" and c.get("reason") for c in trace["fields"])


def test_validation_bad_type_string_number_empty_tail_partial_isolation():
    raw = "每天饮食预算45元；30岁；身高175厘米；BMI 25.7；合理预算40元；日常健康记录；爱吃鱼。"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    state = State("s-bad-values")
    facts = [
        proposal("daily_budget_rmb", 40, "合理预算40元"),
        proposal("age", True, "30岁"), proposal("age", "30", "30岁"),
        proposal("height_cm", "175", "身高175厘米"),
        proposal("weight_kg", 0, "BMI 25.7"), proposal("weight_kg", -5, "BMI 25.7"),
        proposal("weight_kg", 25.7, "BMI 25.7"),
        proposal("sex", "未知", "日常健康记录"), proposal("goals", ["早睡"], "日常健康记录"),
        proposal("fixed_schedule", [{"day_of_week": "Tue", "start_time": "19:00", "end_time": "18:00", "label": "组会"}], "体重"),
        proposal("labs", [{"name": "血糖", "value": "6.4", "unit": "mmol/L"}], "血糖"),
        proposal("raw_text", "无", "爱吃鱼"), proposal("user_id", "u", "爱吃鱼"),
        proposal("plan_start_date", "2030-01-01", "今天开始"), proposal("unknown", 44, "30岁"),
    ]
    client = Client(response(facts))
    manager = default_manager(client)
    assert extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    assert p.profile.age is None and p.profile.height_cm is None and p.profile.weight_kg is None
    assert p.profile.daily_budget_rmb is None
    assert p.profile.plan_start_date == TODAY.isoformat()
    assert p.profile.raw_text == raw
    assert p.profile.fixed_schedule == [] and p.profile.labs == [] and p.profile.goals == []


def test_mixed_valid_invalid_leaves_isolated_at_field_granularity():
    raw = "每天饮食预算45元；周三19:00至21:00组会；体重63.5公斤"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw, constraints=["原条件"], goals=[]), today=TODAY)
    state = State("s-mixed")
    client = Client(response([proposal("daily_budget_rmb", 45, "每天饮食预算45元"),
                              proposal("fixed_schedule", [{"day_of_week": "Wed", "start_time": "19:00", "end_time": "21:00", "label": "组会"}], "周三19:00至21:00组会"),
                              proposal("weight_kg", 0, "体重63.5公斤")]))
    manager = default_manager(client)
    assert extract_entry_profile(p, model_manager=manager, ledger=manager.bind(state.session_id), state=state)
    assert p.profile.weight_kg is None and p.profile.constraints == ["原条件"] and p.profile.goals == []
    assert p.profile.daily_budget_rmb == 45
    assert p.profile.fixed_schedule[0].day_of_week == "Wed"


@pytest.mark.parametrize("script", ["not json", "null", "[]", "{}", json.dumps({"facts": "bad", "candidates": [], "uncertainties": []}),
                                    json.dumps({**json.loads(response()), "extra": 1}),
                                    '{"facts":[],"facts":[],"candidates":[],"uncertainties":[]}',
                                    '{"facts":[{"path":"age","value":NaN,"quote":"29岁","confidence":1}],"candidates":[],"uncertainties":[]}',
                                    '[{"path":"age","value":29,"quote":"29岁","confidence":1}]'],
                     ids=["prose", "null", "array", "missing", "bad-shape", "extra", "duplicate", "nan", "bare-list"])
def test_bad_output_does_not_block_next_expert(script):
    registry = Registrar()
    client = Client(script)
    model = default_manager(client)
    service = EngineService(registry, model_manager=model, runner=InlineRunner())
    start = service.start_chat(UserHealthProfile(raw_text="29岁，爱吃鱼"), eval_mode=True)
    finished = service.wait(start.session_id, 3)
    assert start.status == "running" and finished.status == "completed"  # experts may fail without blocking closure
    assert registry.profiles and all(p.raw_text == "29岁，爱吃鱼" for p in registry.profiles)
    assert finished.profile.age is None and finished.profile.plan_start_date == str(service._clock())
    assert len(client.calls) <= 2


def test_first_conversation_only_one_attempt_and_run_single_does_not_call_reader():
    p = ProfileManager.start(UserHealthProfile(raw_text="29岁，每日饮食预算45元"), today=TODAY)
    state = State("s-once")
    client = Client(response([proposal("age", 29, "29岁"), proposal("daily_budget_rmb", 45, "每日饮食预算45元")]),
                    response([proposal("age", 33, "29岁")]))
    manager = default_manager(client)
    ledger = manager.bind(state.session_id)
    ok = extract_entry_profile(p, model_manager=manager, ledger=ledger, state=state)
    assert ok
    assert (p.profile.age, p.profile.daily_budget_rmb) == (29, 45)
    after = p.profile.model_copy(deep=True)
    assert extract_entry_profile(p, model_manager=manager, ledger=ledger, state=state) is False
    assert p.profile == after and len(ledger.records) == 1 and len(client.calls) == 1
    mg = manager.summarize(state.session_id)
    assert mg.llm_calls == 1 and mg.total_tokens == 18
    assert state.evidences


@pytest.mark.parametrize("failure", ["timeout", "offline", "config", "unexpected"])
def test_model_failures_record_attempts_and_retain_profile(failure, monkeypatch):
    if failure == "config":
        for name in model_client.MODEL_ENV:
            monkeypatch.delenv(name, raising=False)
        client = Client()
        model = ModelCallManager()
        manager = ProfileManager.start(UserHealthProfile(raw_text="29岁"), today=TODAY)
    else:
        error = {"timeout": TimeoutError("socket"),
                 "offline": OSError("unexpected client error"),
                 "unexpected": RuntimeError("unexpected client error")}[failure]
        client = Client(error, error, error)
        model = default_manager(client)
        manager = ProfileManager.start(UserHealthProfile(raw_text="29岁"), today=TODAY)
    state = State("s-error")
    before = manager.profile.model_copy(deep=True)
    ledger = model.bind(state.session_id)
    assert extract_entry_profile(manager, model_manager=model, ledger=ledger, state=state) is False
    assert manager.profile == before
    if failure == "timeout":
        assert 1 <= len(ledger.records) <= 2
        assert ledger.records[0].prompt_tokens is None
    elif failure == "config":
        assert len(client.calls) == 0 and len(ledger.records) == 0
    elif failure == "offline":
        assert len(client.calls) <= 3  # direct caller contract: retry only bounded in same attempt
    else:
        assert len(client.calls) <= 3


def test_concurrent_matching_and_nonmatching_requests_keep_session_scoped_profiles():
    barrier = Barrier(2)

    def client(raw):
        zero = "每日预算0元" in raw
        return ChatCompletion(response([proposal("daily_budget_rmb", 0 if zero else 45,
                                                "每日预算0元" if zero else "每日预算45元")]), 17, 6)

    class PairClient(Client):
        def complete(self, messages, *, timeout):
            self.calls.append(copy.deepcopy(messages))
            barrier.wait(timeout=3)
            return client(messages[1]["content"])

    c = PairClient(None, None)
    model = default_manager(c)
    paired = []

    def invoke(index):
        raw = "每日预算45元" if index % 2 else "每日预算0元"
        manager = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
        state = State(f"s-{index}")
        outcome = extract_entry_profile(manager, model_manager=model, ledger=model.bind(state.session_id), state=state)
        paired.append((outcome, manager, state))
        return state.session_id

    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(invoke, range(4)))
    assert all(ok for ok, _, _ in paired)
    for idx, (_, manager, _) in enumerate(sorted(paired, key=lambda row: row[2].session_id)):
        assert manager.profile.daily_budget_rmb == (45 if idx % 2 else 0)
        assert manager.profile.raw_text == ("每日预算45元" if idx % 2 else "每日预算0元")
        assert len(model.records(f"s-{idx}")) == 1 and model.summarize(f"s-{idx}").total_tokens == 23


def test_condition_update_during_extraction_keeps_new_value_and_does_not_get_autoincrement_twice():
    enter, release = Event(), Event()
    raw = "每日饮食预算45元，不吃花生"
    manager = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)

    class PausedClient(Client):
        def complete(self, messages, *, timeout):
            enter.set()
            release.wait(timeout=3)
            return ChatCompletion(response([proposal("daily_budget_rmb", 45, "每日饮食预算45元"),
                                            proposal("dietary_preferences", ["不吃花生"], "不吃花生")]), 5, 4)

    client = PausedClient(None)
    model = default_manager(client)
    state = State("s-racing")
    ledger = model.bind(state.session_id)
    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(extract_entry_profile, manager, model_manager=model, ledger=ledger, state=state)
        assert enter.wait(timeout=3)
        manager.apply_patch({"daily_budget_rmb": 35})
        release.set()
        assert future.result(timeout=5)
    assert manager.profile.daily_budget_rmb == 35
    assert manager.profile.dietary_preferences == ["不吃花生"]


def test_profile_provenance_roundtrips_and_private_proposal_does_not_endure():
    p = ProfileManager.start(UserHealthProfile(raw_text="29岁，每天饮食预算45元"), today=TODAY)
    state = State("s-round")
    client = Client(response([proposal("age", 29, "29岁"), proposal("daily_budget_rmb", 45, "每天饮食预算45元")]))
    model = default_manager(client)
    extract_entry_profile(p, model_manager=model, ledger=model.bind(state.session_id), state=state)
    again = UserHealthProfile.model_validate_json(p.profile.model_dump_json())
    assert verify_entry_provenance(again)["accepted_paths"] == ["age", "daily_budget_rmb"]
    evidence_map = dict(again.model_extra["entry_evidence"])
    evidence_map["ev_entry_profile_daily_budget_rmb"] = {"quote": "29岁", "value": 45}
    fake = again.model_copy(deep=True)
    fake.model_extra["entry_evidence"] = evidence_map
    fake.model_extra["entry_provenance"]["fields"] = [{"path": "daily_budget_rmb", "value": 45,
                                                      "normalized_value": 45, "quote": "29岁",
                                                      "source": "utterance", "status": "VERIFIED",
                                                      "checked_quote": True,
                                                      "evidence_id": "ev_entry_profile_daily_budget_rmb"}]
    assert verify_entry_provenance(fake)["accepted_paths"] == []


def test_start_returns_running_quickly_under_blocking_model_and_same_kind_strategies():
    entered, release = Event(), Event()
    class Blocking(Client):
        def complete(self, messages, *, timeout):
            entered.set()
            assert release.wait(3)
            return ChatCompletion(response([proposal("age", 29, "29岁")]), 8, 2)
    client = Blocking(None)
    model = default_manager(client)
    registry = Registrar()
    service = EngineService(registry, model_manager=model)
    started = service.start_chat(UserHealthProfile(raw_text="29岁"), mode="dynamic", eval_mode=True)
    assert started.status == "running"
    assert entered.wait(3)
    assert started.profile.age is None
    release.set()
    finished = service.wait(started.session_id, 3)
    assert finished.status == "completed" and finished.profile.age == 29
    assert finished.total_token_usage.llm_calls == 1
    assert all(a.token_usage.llm_calls == 0 for a in finished.artifacts)
    assert [p.age for p in registry.profiles] == [29, 29, 29]
    assert finished.profile.model_extra["entry_provenance"]["fields"]
    assert len(service.read_events(started.session_id)[0]) == len(finished.events)
    assert SessionSnapshot.model_validate_json(finished.model_dump_json()) == finished


@pytest.mark.parametrize("raw,quote", [
    ("我朋友每天餐费42元", "每天餐费42元"),
    ("我每天交通预算42元", "预算42元"),
    ("我每天预算42分钟", "每天预算42分钟"),
])
def test_budget_requires_own_daily_monetary_source(raw, quote):
    p = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    manager = default_manager(Client(response([proposal("daily_budget_rmb", 42, quote)])))
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind("budget-test"))
    assert p.profile.daily_budget_rmb is None


def test_explicit_null_survives_valid_spoken_amount():
    raw = "我每天餐费42元"
    p = ProfileManager.start(UserHealthProfile(raw_text=raw, daily_budget_rmb=None), today=TODAY)
    manager = default_manager(Client(response([proposal("daily_budget_rmb", 42, raw)])))
    extract_entry_profile(p, model_manager=manager, ledger=manager.bind("explicit-null"))
    assert p.profile.daily_budget_rmb is None
    assert verify_entry_provenance(p.profile)["paths"]["daily_budget_rmb"]["source"] == "form"
