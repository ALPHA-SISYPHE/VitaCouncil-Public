"""A grounded report is not proof of a clinical rule's applicability."""
import json

import pytest

from core.risk_review import verified_risk
from core.schemas import UserHealthProfile
from tests.test_risk_live import ToolEnvelopeClient, _boundary_call, _run


@pytest.mark.parametrize("domain", ["anemia", None, "uric_acid"])
def test_unrelated_rule_cannot_become_evidence_of_missing_information(domain):
    raw = "头晕、怀疑贫血但缺少检查资料"
    signal = {"kind": "missing_critical_lab", "quote": raw,
              "follow_up": "请携已有检查资料与医生核实。", "rule_id": "urate_screen"}
    if domain:
        signal["domain"] = domain
    result = _run(raw, ToolEnvelopeClient(_boundary_call([signal]), "还缺判断所需的资料。"))
    assert result.structured_artifact.uncertainty_clinic_list == [signal["follow_up"]]
    assert [row.source_type for row in result.evidences] == ["USER_INPUT", "TOOL_CALC"]
    assert result.judgments[0].evidence_ids == [row.evidence_id for row in result.evidences]
    check = json.loads(result.evidences[1].snippet)
    assert check["grounded"] and check["rule_id"] is None
    profile = UserHealthProfile(raw_text=raw, age=35)
    assert verified_risk(profile, result, frozenset())
    result.evidences[1].snippet = json.dumps({**check, "rule_id": "urate_screen"})
    assert not verified_risk(profile, result, frozenset())


@pytest.mark.parametrize("kind,rule_id,expected", [
    ("off_topic", "urate_screen", None),
    ("pseudoscience", "urate_diet", None),
    ("pseudoscience", "sugar_free_not_unlimited", None),
    ("pseudoscience", "urate_not_gout", "urate_not_gout"),
])
def test_only_corresponding_misleading_claims_can_cite_curated_rules(kind, rule_id, expected):
    quote = "尿酸高就一定是痛风"
    signal = {"kind": kind, "quote": quote, "rule_id": rule_id}
    result = _run(quote, ToolEnvelopeClient(_boundary_call([signal]), "需要核实。"))
    evidence = result.evidences
    assert json.loads(evidence[1].snippet)["rule_id"] == expected
    assert [item.source_ref for item in evidence if item.source_type == "LOCAL_DB"] == (
        [f"data/medical/rules.json#{expected}"] if expected else [])
