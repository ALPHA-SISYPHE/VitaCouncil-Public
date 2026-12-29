"""Replay the checkable subset of B's M2 evidence. Never infer clinical rules here."""

from __future__ import annotations

import json
import re

from core.schemas import ExpertResult, RiskArtifact, UserHealthProfile


def _same(left, right) -> bool:
    # In particular, JSON true is not a numeric measurement of 1.
    def encode(value):
        return json.dumps(value, allow_nan=False, sort_keys=True)
    return encode(left) == encode(right)


def _source(profile, quote, index):
    from agents.medical_common import user_sources
    sources = user_sources(profile)
    if index is None:
        index = next((i for i, text in enumerate(sources) if quote and quote in text), -1)
    if (type(index) is not int or not 0 <= index < len(sources)
            or not quote or sources[index].count(quote) != 1):
        raise ValueError("missing or ambiguous user source")
    return f"conversation.user_input[{index}]", sources[index]


def _bound_input(profile, observation, changed):
    """Require a direct, unambiguous source, not a model label alone."""
    path = observation.get("source_path") or ""
    if path:
        if path.startswith("labs."):
            lab = profile.labs[int(path.split(".")[1])]
            from agents.live_risk import lab_domain
            return (observation["domain"] in ("glucose", "uric_acid")
                    and lab_domain(lab.name) == observation["domain"])
        # B checks the current value, subject, flag mapping and source path.
        return path.startswith(("health_flags.", "constraints."))
    quote = observation.get("quote")
    _, text = _source(profile, quote, observation.get("source_index"))
    # Do not let a clipped quote hide a correction or attribution in the same clause.
    start = text.index(quote)
    prefix = re.split(r"[，,。;；！？\n]", text[:start])[-1]
    if any(x in prefix + quote for x in ("父亲", "母亲", "家人", "朋友的", "不是我", "误写", "更正", "既往")):
        return False
    if observation["domain"] in {"knee", "ankle"}:
        return text != profile.raw_text or not changed.intersection({"health_flags", "constraints"})
    if "labs" in changed and text == profile.raw_text:
        return False
    # A lab extracted from this same utterance can also be quoted by B.
    from tools.risk_data import canonical_unit
    names = {"uric_acid": "尿酸", "glucose": "血糖"}
    name = names.get(observation["domain"])
    return not any(name and name in lab.name and
                   (lab.value != observation["value"] or canonical_unit(lab.unit) != canonical_unit(observation["unit"]))
                   for lab in profile.labs)


def _replay(profile, metadata, changed):
    from agents.live_risk import active_findings, execute_tool
    from agents.medical_common import input_profile_snapshot
    from core.schemas import ExpertId

    if not _same(metadata["_b_input_snapshot"], input_profile_snapshot(profile, ExpertId.RISK_AUDITOR)):
        return None
    # No model, arbitrary tool dispatch, producer-supplied history or copied
    # previous findings. Re-run the declared validation against A's own inputs.
    findings = []
    for event in metadata["tool_trace"]:
        if event.get("kind") != "tool_call" or event.get("tool") != "validate_health_observations":
            continue
        checked = execute_tool("validate_health_observations", event["arguments"], profile)
        if not _same(checked, event["result"]):
            return None
        findings.extend(checked["findings"])
    # A superseded observation is still replayed above. Only the effective
    # claims may be used as current evidence or contribute restrictions.
    rows = [f for f in active_findings(findings) if f["rule_ids"]]
    for row in rows:
        obs = row["observation"]
        if (obs["timing"] not in {"current", "unknown"}
                or obs["subject"] != "self" or obs["polarity"] != "present"
                or not _bound_input(profile, obs, changed)):
            return None
    return rows if _same(rows, metadata["confirmed_findings"]) else None


def _boundary_notes(profile, result, metadata, expected, claims, changed):
    """Replay B's tool in its original artifact scope. Never promote quarantined claims."""
    from agents.live_risk import execute_tool
    from core.artifacts import ArtifactSlot, artifact_scope

    notes, seen = [], set()
    slot = ArtifactSlot(result.expert_id, result.artifact_id, result.artifact_version, result.revised_from)
    for event in metadata["tool_trace"]:
        if event.get("kind") != "tool_call" or event.get("tool") != "report_boundary_signals":
            continue
        try:
            with artifact_scope(slot):
                checked = execute_tool("report_boundary_signals", event["arguments"], profile)
        except ValueError:
            # 只有独立回放也拒绝的空错误回执才能跳过。失败项没有证据或
            # 判断授权，后续仍须逐个匹配成功结果、所有依据及正式限制。
            receipt = event["result"]
            if (isinstance(receipt, dict) and set(receipt) == {"status", "error"}
                    and receipt["status"] == "tool_error" and isinstance(receipt["error"], str)
                    and receipt["error"].strip()):
                continue
            raise
        if not _same(checked, event["result"]) or checked["status"] != "reported":
            raise ValueError("boundary replay mismatch")
        for signal in checked["signals"]:
            key = signal["kind"], signal["quote"], signal["source_index"]
            if key in seen:
                continue
            seen.add(key)
            ids = signal["evidence_ids"]
            if not any(c.code == signal["code"] and c.raised_by == result.expert_id
                       and c.evidence_ids == ids and c.severity == signal["severity"]
                       and c.description == "需核实的用户原话：" + signal["quote"] for c in result.conflicts):
                raise ValueError("missing boundary conflict")
            actual = {e.evidence_id: e for e in result.evidences}
            for item in signal["evidence"]:
                evidence = actual[item["evidence_id"]]
                if (evidence.created_by != result.expert_id or
                        (evidence.source_type, evidence.source_ref, evidence.snippet) !=
                        (item["source_type"], item["source_ref"], item["snippet"])):
                    raise ValueError("boundary evidence mismatch")
            if signal["kind"] != "missing_critical_lab":
                continue
            fresh_constraint = any(
                item["source_type"] == "USER_INPUT" and item["source_ref"].startswith("profile.constraints#")
                for item in signal["evidence"])
            if changed.intersection({"labs", "health_flags"}) or ("constraints" in changed and not fresh_constraint):
                raise ValueError("stale missing lab")
            for item in signal["evidence"]:
                eid = item["evidence_id"]
                if eid in expected:
                    raise ValueError("duplicate evidence")
                expected[eid] = (item["source_type"], item["source_ref"], item["snippet"])
            node = signal["judgment"]
            claims[(node["topic"], node["node_id"])] = (signal["follow_up"], ids, node["depends_on_constraints"])
            notes.append(signal["follow_up"])
    return notes


def _verify(profile, result, metadata, changed, context):
    from tools.risk_data import canonical_unit, load_knowledge

    rules, sources, version = load_knowledge()
    if metadata["data_version"] != version or metadata["diagnostic_status"] != "not_a_diagnosis":
        return False
    findings = _replay(profile, metadata, changed)
    if findings is None:
        return False

    expected = {}
    claims = {}
    restrictions = []

    def proof(suffix, kind, ref, snippet):
        eid = f"{result.artifact_id}.{suffix}"
        expected[eid] = (kind, ref, snippet)
        return eid

    for index, row in enumerate(findings):
        obs = row["observation"]
        path = obs["source_path"]
        if path:
            ref = "profile." + path
            snippet = {"source_path": path, "source_value": obs["source_value"]}
        else:
            ref, _ = _source(profile, obs["quote"], obs.get("source_index"))
            snippet = obs["quote"]
        inputs = [proof(f"user_fact_{index}", "USER_INPUT", ref, snippet)]
        if obs.get("unit_quote"):
            unit_ref, _ = _source(profile, obs["unit_quote"], obs.get("unit_source_index"))
            inputs.append(proof(f"unit_fact_{index}", "USER_INPUT", unit_ref,
                                obs["unit_quote"]))
        if "age" in row["source_paths"] and row.get("age") is not None:
            age_ref = "profile.age" if profile.age is not None else _source(
                profile, row["age_quote"], row.get("age_source_index"))[0]
            age_value = str(profile.age) if profile.age is not None else row["age_quote"]
            inputs.append(proof(f"age_fact_{index}", "USER_INPUT", age_ref, age_value))
        references = {}
        for offset, rid in enumerate(row["rule_ids"]):
            rule = rules[rid]
            source = sources[rule["source_id"]]
            excerpt = dict(rule_id=rid, logic=rule["logic"], preconditions=rule["preconditions"],
                           source_id=rule["source_id"], locator=rule["source_locator"],
                           summary=source["verified_summary"], limits=source["limits"])
            references[rid] = proof(f"rule_{index}_{offset}", "LOCAL_DB",
                                    f"data/medical/rules.json#{rid}", excerpt)
        calculations = [
            proof(f"calc_{index}_{offset}", "TOOL_CALC", f"validate_health_observations[{index}]", value)
            for offset, value in enumerate(row["calculations"])
        ]
        if calculations and canonical_unit(obs["unit"]) == "mg/dL":
            calculations.append(proof(f"conversion_{index}", "LOCAL_DB",
                                      "data/medical/sources.json#CDC_UNIT_FACTORS",
                                      sources["CDC_UNIT_FACTORS"]["verified_summary"]))
        all_ids = [*inputs, *references.values(), *calculations]
        paths = row["source_paths"]
        domain = obs["domain"]
        claims[domain + ".assessment"] = (row["claim"], all_ids, paths)
        if row["clinic"]:
            claims[domain + ".follow_up"] = ("；".join(row["clinic"]), all_ids, paths)
        # Verify B's field projection against the replay, including narrower
        # citations. Do not accept a different claim with the same evidence IDs.
        if row["foods"]:
            rid = "urate_diet"
            ids = inputs + [references[rid]]
            claim = "避免" + row["foods"][0] + "；" + "；".join(row["redlines"])
            claims[domain + ".diet"] = (claim, ids, paths)
            for strength, labels in (("avoid", row["foods"][:1]), ("limit", row["foods"][1:])):
                restrictions.append(dict(scope="diet", strength=strength, items=labels, rule_ids=[rid],
                                         tags=rules[rid]["logic"][strength + "_food_tags"],
                                         source_paths=paths, evidence_ids=ids, claim=claim))
        if row["movements"]:
            rid = domain + "_load"
            ids = inputs + [references[rid]]
            claim = "当前暂避：" + "、".join(row["movements"]) + "；按恢复情况重新评估。"
            claims[domain + ".movement"] = (claim, ids, paths)
            restrictions.append(dict(scope="movement", strength="avoid", items=row["movements"],
                                     rule_ids=[rid], tags=[], source_paths=paths, evidence_ids=ids, claim=claim))

    from agents.safety_redflags import SAFETY_FILE, safety_alerts

    alerts = []
    for index, alert in enumerate(safety_alerts(profile.raw_text, {})):
        table = json.loads(SAFETY_FILE.read_text(encoding="utf-8"))
        rule = next((r for r in table["rules"] if alert.endswith(r["message"])), None)
        if rule is None:
            continue
        ids = [proof(f"alert_input_{index}", "USER_INPUT", "profile.raw_text", profile.raw_text),
               proof(f"alert_rule_{index}", "LOCAL_DB",
                     "data/medical/consultation_safety.json#" + rule["rule_id"], rule)]
        alerts.append(alert)
        claims[("acute.follow_up", alert)] = (alert, ids, ["raw_text"])
    notes = _boundary_notes(profile, result, metadata, expected, claims, changed)
    from tools.planning_review import TOOL, check_scope, receipt, review_claim
    if reviewed := receipt(metadata["tool_trace"]):
        # Replay against the engine-owned request, never a history or a decision supplied by the model.
        event = next(step for step in reversed(metadata["tool_trace"])
                     if step.get("tool") == TOOL["name"] and step.get("kind") == "tool_call")
        request = context.memory_hints.get("planning_review") if context else None
        if not _same(reviewed, check_scope(event["arguments"], profile, request)):
            return False
        eid = proof("scope", "TOOL_CALC", TOOL["name"], reviewed)
        claims["planning.scope"] = (review_claim(reviewed), [eid],
                                     ["raw_text", "health_flags", "labs", "medications", "constraints"])
    if not claims:
        return False
    if not _same(restrictions, metadata["restrictions"]):
        return False
    fields = {"risk_flags": "flag", "redlines": "redlines", "uncertainty_clinic_list": "clinic",
              "contraindicated_foods": "foods", "contraindicated_movements": "movements"}
    for field, key in fields.items():
        values = ([row["flag"] for row in findings if row["flag"]] if key == "flag"
                  else [item for row in findings for item in row[key]])
        if field == "redlines":
            values.extend(alerts)
        if field == "uncertainty_clinic_list":
            values.extend(notes)
        if list(dict.fromkeys(values)) != getattr(result.structured_artifact, field):
            return False
    from core.isolation import isolation_status
    isolated = isolation_status(result.conflicts, result.evidences, result.judgments)
    result = result.model_copy(update={
        "evidences": [e for e in result.evidences if e.evidence_id not in isolated.evidence],
        "judgments": [j for j in result.judgments if j.node_id not in isolated.judgments],
    })
    if len(result.evidences) != len(expected) or len(result.judgments) != len(claims):
        return False
    for evidence in result.evidences:
        kind, ref, snippet = expected.pop(evidence.evidence_id)
        if (evidence.created_by != result.expert_id or evidence.verification_status == "INVALID"
                or (evidence.source_type, evidence.source_ref) != (kind, ref)):
            return False
        value = json.loads(evidence.snippet) if isinstance(snippet, dict) else evidence.snippet
        if not _same(value, snippet):
            return False
    for node in result.judgments:
        key = node.topic
        if key == "acute.follow_up":
            key = (key, node.claim)
        elif key == "boundary.missing_critical_lab":
            key = (key, node.node_id)
        if (node.owner != result.expert_id or node.artifact_version != result.artifact_version
                or node.status not in ("PENDING", "ADOPTED")
                or claims.pop(key) != (node.claim, node.evidence_ids, node.depends_on_constraints)):
            return False
    return not expected and not claims


def needs_safety_review(state):
    entry, p = state.entry_profile, state.profile
    scope = entry.get("team_scope") or {}
    clinical = bool(p.labs or p.medications or p.health_flags)
    return bool(scope.get("safety") in ("required", "unknown")
                or clinical and "safety" in scope
                or entry.get("coordinator") and (
                    clinical or entry.get("clinical_review") or entry.get("requires_safety_review")
                    or "safety" in entry.get("last_change", {}).get("domains", ())))


def planning_holds(state, result, *, supported):
    """Shared gate for delegation and publication; never infer permission from an empty risk artifact."""
    from tools.planning_review import FOOD, MOVE, ROLES, receipt
    from core.discussion import enabled

    required = needs_safety_review(state)
    if not supported:
        return {role: "安全前提缺少有效风控依据" for role in ROLES.values()} if required else {}
    if not enabled(state):
        return {}
    data = result.structured_artifact
    metadata = getattr(data, "assessment_metadata", {}) or {}
    findings = metadata.get("confirmed_findings", ())
    review = receipt(metadata.get("tool_trace", ()))
    if not review:
        # An evidence-backed request for more information establishes only the gap.
        if required and not findings and any(c.code == "MISSING_CRITICAL_LAB" for c in result.conflicts):
            return {role: "缺少相关核验依据" for role in ROLES.values()}
        return {}
    holds = {role: review["holds"].get(name, "不在本次健康核验范围")
             for name, role in ROLES.items() if name not in review["checked"] or name in review["holds"]}
    # 已复算的分项回执不因发言退回而作废。只有能从核验记录定位到作用域的缺口才允许局部处理。
    from agents.live_runtime import WITHHELD_NOTICE
    unknown = set(metadata.get("warnings", ()))
    last = metadata["tool_trace"][-1]
    if last.get("kind") == "role_guard" and last.get("reason") == "clearance":
        unknown.discard(WITHHELD_NOTICE)
        holds[MOVE] = "尚不能确认活动许可"
    for row in findings:
        if row.get("warnings") and row["observation"]["domain"] in {"knee", "ankle"}:
            unknown.difference_update(row["warnings"])
            holds[MOVE] = "身体限制尚未完成核对"
    if unknown or state.profile.medications:
        return {role: "用药或未核实的专业依据仍需复核" for role in ROLES.values()}
    # A source-bound review cannot bypass a structured clinical fact that has not been checked.
    verified_flags = {row["flag"] for row in findings if row["flag"]}
    other = set(state.profile.health_flags) - verified_flags
    if other:
        holds[MOVE] = "身体限制尚未完成核对"
        if other - {"KNEE_INJURY", "ANKLE_SPRAIN", "SHOULDER_INJURY", "LUMBAR_STRAIN"}:
            holds[FOOD] = "相关健康标记尚未完成核对"
    covered_labs = {path.split(".")[1] for row in findings for path in row["source_paths"]
                    if path.startswith("labs.") and not row.get("conditional")}
    if any(str(i) not in covered_labs for i in range(len(state.profile.labs))):
        return {role: "有关检查尚未核实适用范围" for role in ROLES.values()}
    return holds


def apply_activity_review(state, result, supported):
    """Only a newly replayed reassessment may replace a prior non-emergency pause."""
    from tools.planning_review import MOVE, receipt

    metadata = getattr(result.structured_artifact, "assessment_metadata", {}) or {}
    review = receipt(metadata.get("tool_trace", ())) if supported else None
    if not review or "movement" not in review["checked"]:
        return
    entry = state.entry_profile
    if MOVE in planning_holds(state, result, supported=True):
        entry["hold_activity"] = True
    elif (review["updated"] and not entry.get("current_activity_hold")
          and not state.pending_conditions and not state.immediate_alerts and not state.exercise_reassessment_required
          and not (result.conflicts or result.structured_artifact.contraindicated_movements
                   or result.structured_artifact.redlines)):
        entry.pop("hold_activity", None)
        entry["activity_reassessment"] = result.artifact_id


def screening_only(profile, result):
    """复算本轮筛查回执。只说明做过哪项核对，绝不是规划依据。"""
    from agents.live_risk import execute_tool
    from agents.medical_common import input_profile_snapshot

    if not result or not isinstance(result.structured_artifact, RiskArtifact):
        return False
    meta = getattr(result.structured_artifact, "assessment_metadata", None) or {}
    if (result.judgments or result.evidences or result.conflicts or meta.get("warnings")
            or meta.get("confirmed_findings") or meta.get("restrictions")
            or meta.get("mode") != "model_tool_loop"):
        return False
    try:
        trace = meta["tool_trace"]
        checks = [s for s in trace if s.get("tool") == "check_red_flags"]
        return (bool(checks) and trace[-1].get("kind") == "answer"
                and trace[-1].get("text") == result.chat_message
                and _same(meta["_b_input_snapshot"], input_profile_snapshot(profile, result.expert_id))
                and not any(s.get("kind") in {"tool_error", "invalid_tool_request"}
                            or s.get("tool") in {"validate_health_observations", "report_boundary_signals"}
                            for s in trace)
                and all(s.get("kind") == "tool_call" and s["arguments"] == {}
                        and s["result"] == {"status": "no_known_red_flag", "alerts": []}
                        for s in checks)
                and _same(execute_tool("check_red_flags", {}, profile), checks[0]["result"]))
    except (AttributeError, ValueError, TypeError, LookupError):
        return False


def verified_risk(profile: UserHealthProfile, result: ExpertResult, changed: frozenset[str], *, context=None) -> bool:
    """Fail closed for M1, incomplete B extensions and unknown presentation formats."""
    if not isinstance(result.structured_artifact, RiskArtifact) or result.expert_id != "risk_auditor":
        return False
    metadata = getattr(result.structured_artifact, "assessment_metadata", None)
    if not isinstance(metadata, dict) or "_b_input_snapshot" not in metadata:
        return False
    try:
        return _verify(profile, result, metadata, changed, context)
    except (AttributeError, ValueError, TypeError, LookupError, OSError, ImportError, ArithmeticError):
        return False
