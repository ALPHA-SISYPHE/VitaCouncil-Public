"""Follow explicit references; never infer contamination from the reporting role."""
from dataclasses import dataclass

from core.schemas import PublicModel, RiskArtifact

ISOLATION_CODES = frozenset({"PSEUDOSCIENCE_DETECTED", "OFF_TOPIC_DRIFT", "MISSING_CRITICAL_LAB"})


@dataclass(frozen=True)
class IsolationStatus:
    evidence: frozenset[str]
    judgments: frozenset[str]
    missing: frozenset[str]
    text: frozenset[str]

    def repeats(self, value):
        if isinstance(value, str):
            return any(text in value.casefold() for text in self.text)
        if isinstance(value, dict):
            return any(self.repeats(v) for v in value.values())
        if isinstance(value, (tuple, list)):
            return any(self.repeats(v) for v in value)
        return False


def isolation_status(conflicts, evidence, judgments):
    rows = list(conflicts.values()) if isinstance(conflicts, dict) else conflicts
    missing = {c.conflict_id for c in rows if c.code == "MISSING_CRITICAL_LAB"}
    reports = [c for c in rows if c.code in ISOLATION_CODES and c.conflict_id not in missing]
    sources = {c.conflict_id for c in reports}
    tainted = {eid for c in reports for eid in c.evidence_ids}
    text = {c.description.strip().casefold() for c in reports}
    rejected = set()
    while True:
        before = len(tainted), len(rejected)
        for item in evidence:
            if item.source_ref in sources | tainted | rejected:
                tainted.add(item.evidence_id)
            if item.evidence_id in tainted:
                text.add(item.snippet.strip().casefold())
        for node in judgments:
            if ((set(node.evidence_ids) | set(node.depends_on_constraints)) & (tainted | rejected | sources)
                    or any(t and t in node.claim.casefold() for t in text)):
                rejected.add(node.node_id)
        if before == (len(tainted), len(rejected)):
            break
    return IsolationStatus(frozenset(tainted), frozenset(rejected), frozenset(missing), frozenset(text - {""}))


def business_fields(value):
    """Use the same recursive schema projection for isolation and publication."""
    if isinstance(value, PublicModel):
        return {name: business_fields(getattr(value, name)) for name in type(value).model_fields}
    if isinstance(value, (list, tuple)):
        return [business_fields(item) for item in value]
    if isinstance(value, dict):
        return {key: business_fields(item) for key, item in value.items()}
    return value


def retain_for_context(result, status):
    if not status.evidence and not status.text:
        return result
    kept = [node for node in result.judgments if node.node_id not in status.judgments]
    artifact = result.structured_artifact
    if isinstance(artifact, RiskArtifact):
        data = artifact.model_dump()
        for field in type(artifact).model_fields:
            if isinstance(data[field], list):
                data[field] = [v for v in data[field] if not status.repeats(v)]
        artifact = RiskArtifact.model_validate(data)
    elif status.repeats(business_fields(artifact)) or any(e.evidence_id in status.evidence for e in result.evidences):
        return None
    return result.model_copy(update={
        "structured_artifact": artifact, "judgments": kept,
        "evidences": [e for e in result.evidences if e.evidence_id not in status.evidence],
        "chat_message": "已隔离相关内容" if status.repeats(result.chat_message) else result.chat_message,
    })