"""3.1 会话更正回归。已公开的合成开发例及变体，传输替身，不调用线上模型。"""
from __future__ import annotations

import re
import socket
from datetime import timedelta

import pytest

from core.local_archive import LocalArchive, LocalSessionStore, current_scope, scope_for
from core.model_client import ModelCallManager
from core.report_state import effective_report_rows
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_coordinator import Remote, _fact, _receipt, _scope, _talk
from tests.test_team_continuity import START, _trace
from tests.test_v2_report_corrections import check, observation
from tests.test_v2_team_delivery import FOOD, MOVE, RISK

FIRST = "欸还有个事，刚看了眼体检单，尿酸456 μmol/L，没疼过，这就叫痛风了么？"
FIX = "等等，我刚才看串行了，是356，不是456。那你前面那个还算么？"
CONFIRM = "我核实过了，尿酸356 μmol/L。"
OLD = "上轮依赖旧记录的解释"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network activity")
    monkeypatch.setattr(socket.socket, "connect", deny)


def _has_old_number(messages):
    # 排除随机标识中的十六进制片段，仍逐条核对实际消息和证据里的读数。
    return re.search(r"(?<![A-Za-z0-9])456(?![A-Za-z0-9])", str(messages)) is not None


def _lab(value, name="尿酸", unit="μmol/L"):
    return dict(name=name, value=value, unit=unit)


def _hint(text, action="correct", name="尿酸", value=456):
    return _fact("lab_correction", dict(name=name, previous_value=value, action=action), text)


def _consult(client, service, text, *facts, parent=None, readings=(), answer="建议再核实一下原件。", **fields):
    client.facts = [_scope(text, RISK, safety="required", ask_only=True), *facts]
    client.roles[RISK] = ([check(*readings)] if readings else []) + ["先核实报告的信息。"]
    client.replies = [_receipt(answer)] * 2
    started = (service.follow_up_chat(parent.session_id, text) if parent else
               service.start_chat(UserHealthProfile(raw_text=text, **fields)))
    return _trace(service, started)


def _initial(client, service, **fields):
    return _consult(client, service, FIRST, _fact("labs", [_lab(456)], "尿酸456 μmol/L"),
                    readings=[observation(0, "uric_acid", "456", "μmol/L")], answer=OLD, **fields)


def _reply(client, service, parent, text="谢谢呀"):
    client.facts = [_talk(text, "不客气。")]
    return _trace(service, service.follow_up_chat(parent.session_id, text))


@pytest.mark.parametrize("with_hint", [True, False])
def test_correction_then_thanks_restart_and_recheck(tmp_path, with_hint):
    client = Remote()
    path = tmp_path / "synthetic.sqlite3"

    def start(today):
        return EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                             runner=InlineRunner(), clock=lambda: today, coordinator=True,
                             store=LocalSessionStore(LocalArchive(path)), clarification_timeout=None)

    token = current_scope.set(scope_for("synthetic-offline", "amendment"))
    try:
        service = start(START)
        original = _initial(client, service)
        assert original.profile.labs[0].value == 456 and original.final_plan.adopted_judgment_ids
        assert OLD in original.final_plan.summary_markdown
        mark = len(client.seen)
        # 允许专家给有前提的解释，不把缺单位的原话或猜测写入 labs。
        raw = dict(domain="uric_acid", subject="self", timing="current", value=356, quote="是356")
        changed = _consult(client, service, FIX, *([_hint(FIX)] if with_hint else []),
                           parent=original, readings=[raw])
        state = service.store.get(changed.session_id)
        assert "labs" in state.entry_profile["pending_fields"]
        assert not changed.profile.labs and changed.profile.raw_text == FIX
        assert not changed.final_plan.meal_plan and not changed.final_plan.exercise_and_schedule
        risk_messages = [messages for role, messages in client.seen[mark:] if role == RISK]
        assert risk_messages and OLD not in str(risk_messages) and "没疼过" in str(risk_messages)
        assert "尿酸456" not in str(risk_messages) and not _has_old_number(state.follow_up.hints(RISK))
        assert changed.final_plan.adopted_judgment_ids
        assert not any(e.source_ref.startswith("profile.labs.") for e in changed.evidences)
        assert any(e.source_type == "USER_INPUT" and e.snippet == "是356" for e in changed.evidences)
        mark = len(client.seen)
        thanks = _reply(client, service, changed)
        assert client.order[mark:] == ["entry"] and not _has_old_number(client.seen[-1])
        assert not thanks.profile.labs and "456" not in str(thanks.profile.constraints)
        assert not (thanks.profile.model_extra or {}).get("continued_user_inputs")
        # 用新引擎从 SQLite 重建，在另一周确认。失效与跨周是两件不同的事。
        service = start(START + timedelta(days=9))
        pending = _reply(client, service, thanks, "我找下原件")
        assert "labs" in service.store.get(pending.session_id).entry_profile["pending_fields"]
        mark = len(client.seen)
        fixed = _consult(client, service, CONFIRM, _fact("labs", [_lab(356)], "尿酸356 μmol/L"),
                         parent=pending, readings=[observation(0, "uric_acid", "356", "μmol/L")])
        assert not service.store.get(fixed.session_id).entry_profile.get("pending_fields")
        assert [(lab.value, lab.unit) for lab in fixed.profile.labs] == [(356.0, "μmol/L")]
        assert fixed.final_plan.adopted_judgment_ids and not _has_old_number(client.seen[mark:])
        assert any(e.source_ref == "profile.labs.0.value" for e in fixed.evidences)
        assert service.snapshot(original.session_id).profile == original.profile
    finally:
        current_scope.reset(token)


def test_quote_only_withdrawal_does_not_restore_evidence_or_clear_other_restrictions():
    client = Remote()
    service = client.service()
    quote = "尿酸456 μmol/L"
    obs = dict(domain="uric_acid", quote=quote, subject="self", timing="current", value=456, unit="μmol/L")
    initial = _consult(client, service, FIRST, readings=[obs], age=35, constraints=["避免跳跃"])
    assert not initial.profile.labs and initial.final_plan.risk_redlines
    later = _reply(client, service, initial)
    assert quote in later.profile.constraints and later.profile.continued_user_inputs
    withdrawn = _consult(client, service, FIX, parent=later)
    assert withdrawn.profile.constraints == ["避免跳跃"]
    assert not _has_old_number(service.store.get(withdrawn.session_id).follow_up.hints(RISK))
    assert not (withdrawn.profile.model_extra or {}).get("continued_user_inputs")


def test_same_value_requires_a_unique_project_and_blocks_publication():
    client = Remote()
    service = client.service()
    labs = [_lab(456), _lab(456, "血小板", "10^9/L")]
    initial = _consult(client, service, "这两项怎么看？", labs=labs)
    changed = _consult(client, service, FIX, _hint(FIX), parent=initial)
    assert changed.profile.labs == initial.profile.labs
    assert "labs" in service.store.get(changed.session_id).entry_profile["pending_fields"]
    proposed = "明天帮我安排饮食和活动。"
    client.facts = [_scope(proposed, FOOD, MOVE)]
    client.replies = [_receipt("请先确认前一次的更正。")] * 2
    attempt = _trace(service, service.follow_up_chat(changed.session_id, proposed))
    assert not attempt.final_plan.meal_plan and not attempt.final_plan.exercise_and_schedule
    assert {a.expert_id for a in attempt.artifacts} <= {RISK}


def test_only_corrected_measurement_is_retired_and_other_warnings_survive():
    client = Remote()
    service = client.service()
    text = "尿酸456 μmol/L，空腹血糖8.7 mmol/L，没疼过，脚踝扭伤。"
    ankle = dict(domain="ankle", subject="self", timing="current",
                 source_path="health_flags.ANKLE_SPRAIN", source_value=True)
    initial = _consult(client, service, text, age=38, health_flags=["ANKLE_SPRAIN"], constraints=[text],
                       labs=[_lab(456), _lab(8.7, "空腹血糖", "mmol/L")], readings=[
                           observation(0, "uric_acid", "456", "μmol/L"),
                           observation(1, "glucose", "8.7", "mmol/L", measurement="fasting"), ankle])
    assert initial.final_plan.risk_redlines
    mark = len(client.seen)
    raw = "把前面误报的尿酸 456 撤回吧。"
    changed = _consult(client, service, raw, _hint(raw, "withdraw"), parent=initial, readings=[
        observation(0, "glucose", "8.7", "mmol/L", measurement="fasting"), ankle])
    state = service.store.get(changed.session_id)
    assert not state.entry_profile.get("pending_fields") and changed.profile.labs == initial.profile.labs[1:]
    assert changed.profile.health_flags == initial.profile.health_flags
    assert changed.profile.constraints == ["空腹血糖8.7 mmol/L，没疼过，脚踝扭伤"]
    assert state.follow_up.published["risk"]["to_confirm"] == initial.final_plan.uncertainty_clinic_list[1:]
    assert not state.follow_up.published["risk"]["redlines"]
    risk_messages = next(messages for role, messages in client.seen[mark:] if role == RISK)
    assert all(line in str(risk_messages) for line in state.follow_up.published["risk"]["to_confirm"])
    assert not any(line in str(risk_messages) for line in initial.final_plan.risk_redlines)
    assert {r.topic.split(".")[0] for r in changed.judgments} == {"ankle", "glucose"}


@pytest.mark.parametrize("text", [
    "我妈的数值是356，不是456。",
    "我说的是交通预算356元，不是456元。",
    "交通费用是356，不是456。",
    "上次不是456吗？",
    "体检是这个月，去年是356，这次456。",
    "是356.2，不是456.2。",
])
def test_unrelated_or_questioned_number_cannot_revoke_a_result(text):
    client = Remote()
    service = client.service()
    original = _initial(client, service)
    child = _consult(client, service, text, parent=original)
    assert child.profile.labs == original.profile.labs
    assert not service.store.get(child.session_id).entry_profile.get("pending_fields")


def test_tool_cannot_turn_a_denied_number_into_a_new_current_fact():
    client = Remote()
    service = client.service()
    initial = _initial(client, service)
    wrong = dict(domain="uric_acid", subject="self", timing="current", value=456, quote="不是456")
    changed = _consult(client, service, FIX, _hint(FIX), parent=initial, readings=[wrong])
    assert not changed.final_plan.adopted_judgment_ids
    assert not changed.profile.labs
    assert not any(e.source_type == "USER_INPUT" and "456" in e.snippet for e in changed.evidences)
    audit = changed.artifacts[0].structured_artifact.assessment_metadata
    assert not audit["confirmed_findings"]
    assert any(step.get("result", {}).get("rejected") for step in audit["tool_trace"])


def test_same_turn_verified_replacement_keeps_other_facts_and_cannot_reinsert_denied_labs():
    client = Remote()
    service = client.service()
    initial = _initial(client, service)
    both = "我刚刚看错了，尿酸456 μmol/L是旧值，改为尿酸356 μmol/L。"
    fixed = _consult(client, service, both, _hint(both), _fact("labs", [_lab(356)], "尿酸356 μmol/L"),
                     parent=initial, readings=[observation(0, "uric_acid", "356", "μmol/L")])
    assert [lab.value for lab in fixed.profile.labs] == [356]
    assert fixed.final_plan.adopted_judgment_ids
    assert not service.store.get(fixed.session_id).entry_profile.get("pending_fields")
    # 模拟抽取只选择了否认的旧值。它出现在原话里也不能变成新的检验结果。
    wrong = _consult(client, service, both, _hint(both), _fact("labs", [_lab(456)], "尿酸456 μmol/L"),
                     parent=initial)
    assert not wrong.profile.labs
    assert "labs" in service.store.get(wrong.session_id).entry_profile["pending_fields"]


def test_unrelated_lab_cannot_release_an_unresolved_review_and_report_can_resolve_it():
    client = Remote()
    service = client.service()
    initial = _initial(client, service)
    changed = _consult(client, service, FIX, _hint(FIX), parent=initial)
    more = "补充另一项，空腹血糖5.4 mmol/L。"
    glucose = _lab(5.4, "空腹血糖", "mmol/L")
    child = _consult(client, service, more, _fact("labs", [glucose], "空腹血糖5.4 mmol/L"), parent=changed)
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]
    assert [lab.name for lab in child.profile.labs] == ["空腹血糖"]
    raw = "体检报告（更正）\n· 项目 血尿酸｜日期 2026-12-29｜结果 356｜单位 μmol/L｜参考区间 待核实"
    fixed = _consult(client, service, raw, parent=child, readings=[observation(1, "uric_acid", "356", "μmol/L")])
    assert not service.store.get(fixed.session_id).entry_profile.get("pending_fields")
    assert [lab.value for lab in fixed.profile.labs] == [5.4, 356]
    assert effective_report_rows(fixed.profile)[0]["date"] == "2026-12-29"
    assert fixed.final_plan.adopted_judgment_ids


def test_ambiguous_measurements_keep_dated_report_and_pause_planning_until_rechecked():
    client = Remote()
    service = client.service()
    dates = ("2026-11-02", "2026-12-02")
    raw = "体检报告（已核对）\n" + "\n".join(
        f"· 项目 尿酸｜日期 {day}｜结果 456｜单位 μmol/L｜参考区间 待核实" for day in dates)
    original = _consult(client, service, raw)
    child = _consult(client, service, FIX, _hint(FIX), parent=original)
    assert child.profile.labs == original.profile.labs
    assert [row["date"] for row in effective_report_rows(child.profile)] == list(dates)
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]


def test_uncertain_suggestion_keeps_original_as_disputed_and_does_not_authorize_an_edit():
    client = Remote()
    service = client.service()
    original = _initial(client, service)
    text = "456这一项我不太确定，得查一下。"
    child = _consult(client, service, text, _hint(text, "uncertain"), parent=original)
    assert child.profile.labs == original.profile.labs
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]
    assert not child.final_plan.meal_plan and not child.final_plan.exercise_and_schedule


@pytest.mark.parametrize("text", ["不是456，是356。", "等等，是356，不是456。"])
def test_clear_numeric_retraction_cannot_be_bypassed_by_a_direct_reply(text):
    client = Remote()
    service = client.service()
    first = _initial(client, service)
    client.facts = [_talk(text, "照旧就行。")]
    client.roles[RISK] = ["请再核对报告。"]
    client.replies = [_receipt("需要先核实更正后的项目和单位。")] * 2
    mark = len(client.seen)
    changed = _trace(service, service.follow_up_chat(first.session_id, text))
    assert not changed.profile.labs and RISK in client.order[mark:]
    assert changed.final_plan.reply_source != "coordinator"
    assert "照旧就行" not in changed.final_plan.summary_markdown


def test_unmatched_report_withdrawal_cannot_clear_a_pending_measurement():
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    unrelated = "体检报告（撤回）\n· 原项目 尿酸｜原日期 2010-09-10"
    child = _consult(client, service, unrelated, parent=changed)
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]


def test_client_extension_cannot_forge_a_retraction():
    client = Remote()
    service = client.service()
    start = FIRST.index("456")
    first = _initial(client, service, withdrawn_lab_span=[start, start + 3])
    assert not getattr(first.profile, "withdrawn_lab_span", None)
    assert first.final_plan.adopted_judgment_ids
    assert FIRST in str([messages for role, messages in client.seen if role == RISK])


def test_collision_with_budget_needs_confirmation_before_retiring_a_lab():
    client = Remote()
    service = client.service()
    first = _initial(client, service, daily_budget_rmb=456)
    changed = _consult(client, service, "是356，不是456。", parent=first)
    assert changed.profile.labs == first.profile.labs and changed.profile.daily_budget_rmb == 456
    assert "labs" in service.store.get(changed.session_id).entry_profile["pending_fields"]


def test_a_retracted_unit_cannot_be_borrowed_and_part_of_a_row_is_not_a_new_result():
    from agents.medical_common import user_sources

    client = Remote()
    service = client.service()
    initial = _initial(client, service)
    raw = "前面的尿酸456 μmol/L填错，新的结果是356。"
    changed = _consult(client, service, raw, _hint(raw), parent=initial)
    assert changed.profile.raw_text == raw
    assert "μmol/L" not in str(user_sources(changed.profile))
    assert "μmol/L" not in str(service.store.get(changed.session_id).follow_up.history)
    partial = "是尿酸，单位 μmol/L。"
    # 即使模型从前文猜对了数字，也不能补造这一次的完整原始记录。
    child = _consult(client, service, partial, _fact("labs", [_lab(356)], partial), parent=changed)
    assert not child.profile.labs and "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]


@pytest.mark.parametrize("kind", ["complete", "short", "omitted", "missing_quote"])
def test_split_confirmation_reenters_the_verified_profile_after_restart(tmp_path, kind):
    """合成复验链。风控仍只提交原话，与入口独立复核。"""
    client = Remote()
    path = tmp_path / "confirmation.sqlite3"

    def start():
        return EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                             runner=InlineRunner(), clock=lambda: START, coordinator=True,
                             store=LocalSessionStore(LocalArchive(path)), clarification_timeout=None)

    token = current_scope.set(scope_for("synthetic-offline", "natural-confirmation"))
    try:
        service = start()
        original = _initial(client, service)
        partial = dict(domain="uric_acid", subject="self", timing="current", value=356, quote="是356")
        changed = _consult(client, service, FIX, _hint(FIX), parent=original, readings=[partial])
        parent = _reply(client, service, changed, "噢，我去找找原件，谢谢哈。")
        service = start()
        quote = "确认是尿酸，单子上写的是 356 μmol/L"
        raw = quote + "，别再用上一个值了。"
        obs = dict(domain="uric_acid", quote=quote, source_index=0, subject="self",
                   timing="current", value=356, unit="μmol/L")
        lab = _fact("labs", [_lab(356)], "356 μmol/L" if kind == "short" else quote)
        if kind == "missing_quote":
            lab.pop("quote")
        mark = len(client.seen)
        child = _consult(client, service, raw, *([] if kind == "omitted" else [lab]),
                         parent=parent, readings=[obs])
        entry = service.store.get(child.session_id).entry_profile
        assert [(x.name, x.value, x.unit) for x in child.profile.labs] == [("尿酸", 356.0, "μmol/L")]
        assert "labs" in entry["accepted"] and not entry.get("pending_labs") and not entry.get("pending_fields")
        assert child.final_plan.adopted_judgment_ids and "检验资料待确认" not in child.final_plan.summary_markdown
        assert client.order[mark:].count("entry") == 1 and not _has_old_number(client.seen[mark:])
        assert any(e.source_ref == "profile.raw_text" and quote in e.snippet and e.snippet in raw
                   and e.verification_status == "VERIFIED" for e in child.evidences)
        assert any(e.source_ref.startswith("profile.labs.0") and e.verification_status == "VERIFIED"
                   for e in child.evidences)
        later = _reply(client, start(), child)
        assert later.profile.labs == child.profile.labs
        assert service.snapshot(original.session_id).profile == original.profile
    finally:
        current_scope.reset(token)


@pytest.mark.parametrize("complete", [True, False])
def test_short_team_quote_needs_separate_complete_lab_evidence(complete):
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    quote = "确认是尿酸，单子上写的是 356 μmol/L"
    text = quote + "，别再用上一个值了。"
    client.facts = [_scope("确认是尿酸", RISK, safety="required", ask_only=True)]
    if complete:
        client.facts.append(_fact("labs", [_lab(356, unit="umol/L")], quote))
    client.roles[RISK] = ["请核实原件。"]
    client.replies = [_receipt("需要原件佐证。")] * 2
    child = _trace(service, service.follow_up_chat(changed.session_id, text))
    entry = service.store.get(child.session_id).entry_profile
    if complete:
        assert [(lab.value, lab.unit) for lab in child.profile.labs] == [(356, "μmol/L")]
        assert not entry.get("pending_labs") and not entry.get("pending_fields")
        assert any(e.source_ref == "profile.raw_text" and e.snippet == quote for e in child.evidences)
    else:
        assert not child.profile.labs and "labs" in entry["pending_fields"]


@pytest.mark.parametrize("text,label,value,unit", [
    ("我重新核对了，空腹血糖，报告上标的是5.4 mmol/L。", "空腹血糖", 5.4, "mmol/L"),
    ("血糖，结果为 95 mg/dL。", "血糖", 95, "mg/dL"),
])
def test_pending_confirmation_checks_other_projects_and_retains_literal_units(text, label, value, unit):
    client = Remote()
    service = client.service()
    first = _consult(client, service, "请解释记录。", labs=[_lab(6.7, "空腹血糖", "mmol/L")])
    update = "我报错的那项空腹血糖 6.7 请重新核实。"
    pending = _consult(client, service, update, _hint(update, name="空腹血糖", value=6.7), parent=first)
    assert not pending.profile.labs
    obs = observation(0, "glucose", str(value), unit, measurement="fasting")
    fixed = _consult(client, service, text, parent=pending, readings=[obs])
    assert [(lab.name, lab.value, lab.unit) for lab in fixed.profile.labs] == [(label, value, unit)]
    assert not service.store.get(fixed.session_id).entry_profile.get("pending_fields")


@pytest.mark.parametrize("text", [
    "我爸的报告，确认是尿酸，单子上写的是 356 μmol/L。",
    "室友让我问，尿酸，结果是 356 μmol/L。",
    "尿酸，结果是 356 μmol/L，这是她的。",
    "并非尿酸，结果是 356 μmol/L。",
    "确认是尿酸，结果不是 356 μmol/L。",
    "去年的尿酸，结果是 356 μmol/L。",
    "2024年3月的尿酸，结果是 356 μmol/L。",
    "假设尿酸，结果是 356 μmol/L。",
    "尿酸，结果是 356 μmol/L？",
    "尿酸，参考上限是 356 μmol/L。",
    "尿酸，肌酐是 356 μmol/L。",
    "尿酸，另一个指标血糖，结果是 356 μmol/L。",
    "尿酸。化验单上写的是 356 μmol/L。",
    "尿酸\n结果是 356 μmol/L。",
    "尿酸，报告上写的是 356 mmol/L。",
    "尿酸，结果是 356 μmol/L 或 mg/dL。",
    "尿酸，结果是 356。",
    "尿酸，单位 μmol/L。",
    "尿酸，报告编号356，单位μmol/L。",
    "尿酸，结果是 356 μmol/L，旧值 456 μmol/L。",
    "尿酸，结果 356 μmol/L，我的预算是 42 元。",
])
def test_unbound_statement_cannot_release_the_pending_review(text):
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    # 模拟入口误认本人或漏掉限定语。就算模型给出高置信，也需核对完整原件。
    child = _consult(client, service, text, _fact("labs", [_lab(356)], text), parent=changed)
    assert not child.profile.labs
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]
    assert not child.final_plan.meal_plan and not child.final_plan.exercise_and_schedule


@pytest.mark.parametrize("proposal", [False, True])
@pytest.mark.parametrize("text", [
    "邻居的尿酸，报告写的是 356 μmol/L。",
    "小王的尿酸356 μmol/L。",
    "帮同学问下，尿酸，结果是 356 μmol/L。",
    "同学说，尿酸，结果是 356 μmol/L。",
    "尿酸356 μmol/L，这是我同学的。",
    "这份是我舅舅的，尿酸，读数为 356 μmol/L。",
    "报告里是肌酐，血尿酸，结果 356 μmol/L。",
    "尿酸，结果是 356 μmol/L，实际还没有测过。",
])
def test_other_sources_cannot_be_ignored_when_recovering_a_pending_lab(text, proposal):
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    name = "血尿酸" if "血尿酸" in text else "尿酸"
    facts = [_fact("labs", [_lab(356, name)], text)] if proposal else []
    child = _consult(client, service, text, *facts, parent=changed)
    entry = service.store.get(child.session_id).entry_profile
    assert not child.profile.labs and "labs" not in entry["accepted"]
    assert entry["pending_labs"] == [["uric_acid"]] and "labs" in entry["pending_fields"]


@pytest.mark.parametrize("proposal", [False, True])
@pytest.mark.parametrize("text", [
    "餐后血糖，结果 5.2 mmol/L。",
    "糖化血糖5.2 mmol/L。",
    "血糖，结果 5.2 mmol/L，这是我同学的。",
])
def test_a_longer_project_or_trailing_owner_cannot_be_trimmed_to_match(text, proposal):
    client = Remote()
    service = client.service()
    first = _consult(client, service, "请解释记录。", labs=[_lab(6.7, "空腹血糖", "mmol/L")])
    update = "我报错的那项空腹血糖 6.7 请重新核实。"
    pending = _consult(client, service, update, _hint(update, name="空腹血糖", value=6.7), parent=first)
    assert not pending.profile.labs
    facts = [_fact("labs", [_lab(5.2, "血糖", "mmol/L")], text)] if proposal else []
    child = _consult(client, service, text, *facts, parent=pending)
    entry = service.store.get(child.session_id).entry_profile
    assert not child.profile.labs and "labs" not in entry["accepted"]
    assert entry["pending_labs"] == [["glucose"]] and "labs" in entry["pending_fields"]


@pytest.mark.parametrize("text", [
    "我看过原件，尿酸，读数356 μmol/L，是我的。",
    "我重新核实了，尿酸，报告写的是 356 μmol/L，不要再用以前那个了。",
])
def test_null_optional_fields_do_not_block_a_complete_statement(text):
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    proposal = dict(_lab(356), is_abnormal=None, reference_range=None)
    child = _consult(client, service, text, _fact("labs", [proposal], "356 μmol/L"), parent=changed)
    assert [lab.value for lab in child.profile.labs] == [356]
    assert not service.store.get(child.session_id).entry_profile.get("pending_fields")


@pytest.mark.parametrize("lab,confidence", [
    (_lab(456), 1), (_lab(356, unit="mmol/L"), 1), (_lab(356), .2),
    (dict(_lab(356), reference_range="250-400"), 1), (dict(_lab(356), is_abnormal=True), 1),
])
def test_wrong_or_low_confidence_proposal_cannot_be_upgraded_to_confirmation(lab, confidence):
    client = Remote()
    service = client.service()
    changed = _consult(client, service, FIX, _hint(FIX), parent=_initial(client, service))
    text = "尿酸，检验单显示 356 μmol/L。"
    child = _consult(client, service, text, _fact("labs", [lab], text, confidence), parent=changed)
    assert not child.profile.labs
    assert "labs" in service.store.get(child.session_id).entry_profile["pending_fields"]
