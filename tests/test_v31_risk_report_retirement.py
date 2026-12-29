"""只用本机合成传输，核查独立风控报告更正、来源及相邻旧回执的失效。"""

from copy import deepcopy
import json
from uuid import uuid4

import pytest

from api.expert_threads import (
    ExpertTurnRequest, SavedExpert, TurnReceiptRequest, _Threads,
)
from core.schemas import UserHealthProfile
from tests.test_solo_risk_reference import (
    INTERVAL, NEW, OLD, RISK, _batch, _entry, _turn, first, offline,
)


def correction(client):
    client.responses.extend([_entry(NEW, 346), _batch(346, INTERVAL), "同一次检验的读数已重新核对。"])


def test_verified_correction_marks_exactly_the_previous_answer_and_preserves_the_record(first):
    client, runtime, conversation = first
    prior = conversation.previous
    old = prior.model_dump_json()
    correction(client)
    result = _turn(runtime, conversation, NEW)
    assert result.token_usage.llm_calls == 3 and len(client.calls) == 6 and not client.responses
    assert conversation.retired_answers == {1}
    assert conversation.history[1]["content"] == prior.chat_message and conversation.history[0]["content"] == OLD
    assert conversation.history_for_turn("再解释一下") == [conversation.history[i] for i in (0, 2, 3)]
    assert prior.model_dump_json() == old
    assert "supersedes_previous_report" not in result.model_dump()
    assert not result.structured_artifact.risk_flags
    assert not result.structured_artifact.assessment_metadata["restrictions"]


@pytest.mark.parametrize("index,source", [(0, OLD), (1, NEW)])
def test_suspended_value_cannot_return_by_quoting_either_user_message(first, index, source):
    client, runtime, conversation = first
    old_answer = conversation.previous.chat_message
    correction(client)
    _turn(runtime, conversation, NEW)
    query = "重新核对刚才的数字。"
    attempt = dict(domain="uric_acid", subject="self", timing="current", value=486,
                   unit="μmol/L", quote=source, source_index=index)
    client.responses.extend([dict(facts=[]), [("validate_health_observations", dict(observations=[attempt]))],
                             "采用已核准的更正结果。"])
    result = _turn(runtime, conversation, query)
    assert all(old_answer not in str(turn) for turn in client.calls[6:])
    assert result.token_usage.llm_calls <= 3 and conversation.retired_answers == {1}
    artifact = result.structured_artifact
    assert not artifact.risk_flags and not artifact.contraindicated_foods
    audit = artifact.assessment_metadata
    assert [r["observation"]["value"] for r in audit["confirmed_findings"]] == [346.0]
    assert any(e.get("result", {}).get("rejected") for e in audit["tool_trace"])


def test_immediate_idempotent_receipt_and_cancel_share_projection_without_changing_archive(first):
    client, runtime, _ = first
    threads = _Threads(runtime)
    client.responses.extend([_entry(OLD, 486, interval=INTERVAL, correction=False),
                             _batch(486, INTERVAL, first=True), "旧答复供后续核对。"])
    sent = threads.send(RISK, ExpertTurnRequest(profile=UserHealthProfile(raw_text=OLD),
                                               turn_id=str(uuid4()))).for_workspace()
    key = sent.thread_id
    assert "supersedes_previous_report" not in sent.result.model_dump()
    correction(client)
    request = ExpertTurnRequest(thread_id=key, turn_id=str(uuid4()), profile=UserHealthProfile(raw_text=NEW))
    response = threads.send(RISK, request).for_workspace()
    raw = SavedExpert.encode(threads.entries[key])
    expected = response.result.model_dump()
    assert expected["supersedes_previous_report"] is True
    assert b"supersedes_previous_report" not in raw
    assert json.loads(raw)["conversation"]["retired_answers"] == [1]
    receipts = [threads.send(RISK, request),
                threads.receipt(RISK, TurnReceiptRequest(thread_id=key, turn_id=request.turn_id)),
                threads.cancel(RISK, request.turn_id)]
    for packet in receipts:
        assert packet.for_workspace().result.model_dump() == expected
    assert SavedExpert.encode(threads.entries[key]) == raw and not client.responses
    client.responses.extend([dict(facts=[]), "这是后续答疑。"])
    next_result = threads.send(RISK, ExpertTurnRequest(
        thread_id=key, profile=UserHealthProfile(raw_text="把刚才的建议说简单些。"))).for_workspace().result
    assert "supersedes_previous_report" not in next_result.model_dump()
    assert threads.entries[key].conversation.retired_answers == {1}


def as_saved(conversation, prior):
    return SavedExpert(conversation=deepcopy(conversation), initial_turn=None, owner=None, processed=set(),
                       last_turn=None, digest="", last_model_calls=3, previous_result=deepcopy(prior))


@pytest.fixture
def legacy(first):
    client, runtime, conversation = first
    prior = conversation.previous
    correction(client)
    _turn(runtime, conversation, NEW)
    old = as_saved(conversation, prior)
    old.conversation.retired_answers.clear()
    return old


def test_old_archive_is_reviewed_in_memory_and_keeps_both_originals(legacy):
    from api.expert_threads import ExpertTurnResponse
    from core.local_archive import RequestScope

    previous = legacy.previous_result
    current = legacy.conversation.previous
    refs = current.structured_artifact.assessment_metadata["health_references"]
    refs.extend([{"id": "still-current"}, {"id": "earlier", "previous": True}])
    raw = legacy.model_dump_json()
    view = legacy.reviewed_conversation()
    assert view.retired_answers == {1} and not legacy.conversation.retired_answers
    assert view.history[1]["content"] == previous.chat_message
    assert view.previous == current and previous.artifact_id == current.revised_from
    restored = legacy.restore(RequestScope("test", "fake")).conversation
    assert restored.retired_answers == {1} and restored.history_for_turn("有哪些依据？") == view.history_for_turn("")
    for state in (restored, view):
        latest = ExpertTurnResponse.latest("fake", state, previous).for_workspace().result
        assert latest.supersedes_previous_report is True
        assert latest.structured_artifact.assessment_metadata["health_references"] == [{"id": "still-current"}]
        assert state.previous.structured_artifact.assessment_metadata["health_references"] == refs
    assert raw == legacy.model_dump_json()


@pytest.mark.parametrize("wrong", [
    "previous_missing", "previous_value", "previous_owner", "previous_snapshot", "previous_trace",
    "previous_assistant", "current_assistant", "same_result", "changed_unit", "changed_range",
    "scope", "lineage", "version", "no_hint", "invented_quote", "position", "boolean_position",
    "source_hash", "current_hash", "barrier", "blocked_field", "claim_without_trace", "prior_revalidation",
    "observation_owner", "observation_domain", "historical", "negated", "missing_source", "wrong_evidence",
    "evidence_pending", "evidence_other_creator", "two_labs", "incomplete_receipt", "no_match", "red_flag",
])
def test_wrong_or_incomplete_adjacent_receipts_cannot_retire_a_reply(legacy, wrong):
    from api.expert_threads import ExpertTurnResponse
    from core.schemas import ExpertId

    old, state = legacy.previous_result, legacy.conversation
    current = state.previous
    prior = old.structured_artifact.assessment_metadata
    audit = current.structured_artifact.assessment_metadata
    hint = audit["same_report_reference"]
    proof = audit["confirmed_findings"][0]["observation"]
    receipt = next(e for e in audit["tool_trace"] if e.get("tool") == "validate_health_observations")
    evidence = next(e for e in current.evidences if e.source_ref == "profile.labs.0.value")
    if wrong == "previous_missing":
        legacy.previous_result = None
    elif wrong == "previous_value":
        prior["confirmed_findings"][0]["observation"]["value"] = 346
    elif wrong == "previous_owner":
        prior["confirmed_findings"][0]["observation"]["subject"] = "family"
    elif wrong == "previous_snapshot":
        prior["_b_input_snapshot"]["raw_text_sha256"] = ""
    elif wrong == "previous_trace":
        prior["tool_trace"] = []
    elif wrong == "previous_assistant":
        state.history[-3]["content"] = "上一条实际是别的答复"
    elif wrong == "current_assistant":
        state.history[-1]["content"] = "更正后的答复不匹配"
    elif wrong == "same_result":
        state.profile.labs[0].value = 486
    elif wrong == "changed_unit":
        state.profile.labs[0].unit = "mg/dL"
    elif wrong == "changed_range":
        hint["reference_range"] = "180–400 μmol/L"
    elif wrong == "scope":
        state.expert = ExpertId.NUTRITIONIST
    elif wrong == "lineage":
        current.revised_from = "other"
    elif wrong == "version":
        current.artifact_version += 1
    elif wrong == "no_hint":
        del audit["same_report_reference"]
    elif wrong == "invented_quote":
        hint["unchanged_quote"] = "本轮没有这个连续引文"
    elif wrong == "position":
        hint["source_index"] = 1
    elif wrong == "boolean_position":
        hint["source_index"] = False
    elif wrong == "source_hash":
        audit["_b_user_source_hashes"][0] = "wrong"
    elif wrong == "current_hash":
        audit["_b_input_snapshot"]["raw_text_sha256"] = "wrong"
    elif wrong == "barrier":
        audit["_b_blocked_source_hashes"]["labs"] = []
    elif wrong == "blocked_field":
        audit["field_source_state"]["blocked_fields"] = []
    elif wrong == "claim_without_trace":
        audit["tool_trace"] = []
    elif wrong == "prior_revalidation":
        receipt["origin"] = "prior_revalidation"
    elif wrong == "observation_owner":
        proof["subject"] = "family"
    elif wrong == "observation_domain":
        proof["domain"] = "glucose"
    elif wrong == "historical":
        proof["timing"] = "historical"
    elif wrong == "negated":
        proof["polarity"] = "negated"
    elif wrong == "missing_source":
        proof.pop("source_value")
    elif wrong == "wrong_evidence":
        evidence.snippet = "这是靠不住的说明"
    elif wrong == "evidence_pending":
        evidence.verification_status = "PENDING"
    elif wrong == "evidence_other_creator":
        evidence.created_by = ExpertId.NUTRITIONIST
    elif wrong == "two_labs":
        state.profile.labs.append(state.profile.labs[0].model_copy())
    elif wrong == "incomplete_receipt":
        receipt["result"]["status"] = "tool_error"
    elif wrong == "no_match":
        receipt["result"]["findings"] = []
    elif wrong == "red_flag":
        audit["reason"] = "red_flag"
    view = legacy.reviewed_conversation()
    assert not view.retired_answers
    response = ExpertTurnResponse.latest("fake", view, legacy.previous_result).for_workspace()
    assert "supersedes_previous_report" not in response.result.model_dump()


@pytest.mark.parametrize("raw,entry,tools", [
    ("今天体检复查血尿酸346 μmol/L，和上回486比怎么样？", {"facts": [
        {"path": "labs", "quote": "体检复查血尿酸346 μmol/L", "confidence": 1,
         "value": [{"name": "血尿酸", "value": 346, "unit": "μmol/L"}]}]}, _batch(346, None)),
    ("我父亲的血尿酸是346 μmol/L，这两份报告能比较吗？", dict(facts=[]), [
        ("validate_health_observations", {"observations": [dict(domain="uric_acid", subject="family",
         timing="current", quote="血尿酸是346 μmol/L", value=346, unit="μmol/L")]})]),
    ("我没有其他问题，之前的说明能再解释一下吗？", dict(facts=[]), None),
])
def test_retest_family_and_ordinary_questions_do_not_invalidate_the_previous_answer(first, raw, entry, tools):
    client, runtime, conversation = first
    prior = conversation.previous.chat_message
    client.responses.extend([entry, *([tools] if tools else []), "保留原有记录。"])
    _turn(runtime, conversation, raw)
    assert not conversation.retired_answers
    assert conversation.history_for_turn("还有吗？")[1] == {"role": "assistant", "content": prior}
    assert not conversation.supersedes_previous_report


def test_earlier_unrelated_message_survives_the_correction(first):
    from agents.conversation.expert_turn import ExpertConversation

    client, runtime, _ = first
    conversation = ExpertConversation(RISK)
    client.responses.extend([dict(facts=[]), "此前的独立答疑。",
                             _entry(OLD, 486, interval=INTERVAL, correction=False),
                             _batch(486, INTERVAL), "这一段需要被新结果替换。"])
    _turn(runtime, conversation, "怎么读报告的栏目名称？")
    _turn(runtime, conversation, OLD)
    correction(client)
    result = _turn(runtime, conversation, NEW)
    assert result.structured_artifact.assessment_metadata["same_report_reference"]["source_index"] == 1
    assert conversation.retired_answers == {3}
    assert [r["content"] for r in conversation.history_for_turn("继续") if r["role"] == "assistant"] == [
        "此前的独立答疑。", result.chat_message]


def test_immediate_alert_supersedes_all_and_never_becomes_a_reading_change(first):
    client, runtime, conversation = first
    correction(client)
    _turn(runtime, conversation, NEW)
    before = len(client.calls)
    result = _turn(runtime, conversation, "我现在胸痛一直没缓解，还喘不过气。")
    assert result.structured_artifact.assessment_metadata["reason"] == "red_flag"
    assert conversation.emergency_proof and conversation.retired_answers == {1, 3}
    assert not conversation.supersedes_previous_report and len(client.calls) == before


def read_saved_snapshot(data):
    """直接调用只读历史路由，使用合成存储，不启动服务或访问网络。"""
    from types import SimpleNamespace

    from api.local_history import mount_history
    from core.local_archive import RequestScope, current_scope

    row = dict(conversation="chat", kind=RISK.value, key="synthetic", title="样本",
               pinned=False, created=1, updated=2, status="completed", planned=False)
    fake = SimpleNamespace(list=lambda owner, conv: [row], get=lambda key, owner: {"data": data})
    routers = []
    app = SimpleNamespace(middleware=lambda name: lambda fn: fn, include_router=routers.append)
    mount_history(app, SimpleNamespace(store=SimpleNamespace(archive=fake)))
    endpoint, = [r.endpoint for r in routers[0].routes if r.name == "read"]
    token = current_scope.set(RequestScope("owner", "chat"))
    try:
        return endpoint("chat")
    finally:
        current_scope.reset(token)


@pytest.mark.parametrize("previously_retired", [False, True])
def test_local_history_projects_verified_pair_and_keeps_original_text(legacy, previously_retired):
    if previously_retired:
        legacy.conversation.retired_answers.add(1)
    snapshot = legacy.model_dump_json()
    body = read_saved_snapshot(snapshot.encode())
    new = body["singleResult"]
    assert new.supersedes_previous_report is True and body["previousSingle"] is None
    assert [i for i, m in enumerate(body["transcript"]) if m.get("superseded")] == [1]
    assert body["transcript"][1]["content"] == legacy.previous_result.chat_message
    assert body["transcript"][3]["content"] == new.chat_message
    assert [m["content"] for m in body["transcript"] if m["role"] == "user"] == [OLD, NEW]
    assert legacy.model_dump_json() == snapshot


def test_local_history_ignores_untrusted_response_extension_and_missing_proof(legacy):
    current = legacy.conversation.previous
    current.structured_artifact.assessment_metadata.pop("tool_trace")
    current.supersedes_previous_report = True
    body = read_saved_snapshot(legacy.model_dump_json().encode())
    assert "supersedes_previous_report" not in body["singleResult"].model_dump()
    assert body["previousSingle"] == legacy.previous_result
    assert all(not m.get("superseded") for m in body["transcript"])


def test_correction_with_decimal_measurement_and_whole_lab_path_is_supported(first):
    from agents.conversation.expert_turn import ExpertConversation

    client, runtime, _ = first
    state = ExpertConversation(RISK)
    name, interval, unit = "空腹血糖", "3.90–6.10", "mmol/L"
    source = "我35岁。空腹血糖7.8 mmol/L，检验参考3.90–6.10 mmol/L。"
    fixed = "这张里的空腹血糖是5.6 mmol/L，7.8是误抄。区间照旧。"

    def read(value):
        row = dict(name=name, reference_range=interval, unit=unit, value=value)
        obs = dict(domain="glucose", subject="self", timing="current", measurement="fasting", unit=unit,
                   source_path="labs.0", source_value=row, value=value, reference_range=interval)
        return [("validate_health_observations", {"observations": [obs]})]

    revise = _entry(fixed, 5.6, name=name, unit=unit)
    revise["facts"][1]["value"]["previous_value"] = 7.8
    client.responses.extend([
        _entry(source, 7.8, name=name, interval=interval, unit=unit, correction=False), read(7.8), "已核对。",
        revise, read(5.6), "已复核这份报告的读数。"])
    _turn(runtime, state, source)
    _turn(runtime, state, fixed)
    assert state.supersedes_previous_report and state.retired_answers == {1}
