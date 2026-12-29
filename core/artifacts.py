"""专家产物的分配和入库前校验，供单兵和群聊共用。"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from core.schemas import (
    ConflictSignal, EvidenceItem, ExpertId, ExpertResult, FitnessArtifact, JudgmentNode,
    NutritionArtifact, RiskArtifact, TokenUsage,
)


@dataclass
class ArtifactSlot:
    expert: ExpertId
    artifact_id: str
    version: int
    previous_id: str | None
    approved_evidence: tuple[str, ...] = ()

    def identity(self) -> dict:
        return dict(expert_id=self.expert, artifact_id=self.artifact_id,
                    artifact_version=self.version, revised_from=self.previous_id)


_current_slot: ContextVar[ArtifactSlot | None] = ContextVar("vita_artifact_slot", default=None)


@contextmanager
def artifact_scope(slot: ArtifactSlot) -> Iterator[None]:
    token = _current_slot.set(slot)
    try:
        yield
    finally:
        _current_slot.reset(token)


def current_artifact_id() -> str:
    """在专家执行中读取 A 已分配的 ID，可构造可追溯的来源路径。"""
    slot = _current_slot.get()
    if slot is None:
        raise RuntimeError("请在 EngineService 调用的专家内构造产物")
    return slot.artifact_id


def build_expert_result(
    expert_id: ExpertId | str,
    structured_artifact: RiskArtifact | NutritionArtifact | FitnessArtifact | Mapping[str, Any],
    chat_message: str,
    *,
    evidences: Sequence[EvidenceItem] = (),
    judgments: Sequence[JudgmentNode | Mapping[str, Any]] = (),
    conflicts: Sequence[ConflictSignal] = (),
    uncertainties: Sequence[str] = (),
    artifact_evidence_ids: Sequence[str] = (),
) -> ExpertResult:
    """专家填写业务结果；版本、事实入库状态和用量统一由 A 处理。

    artifact_evidence_ids 可指向覆盖完整业务对象的已核验计算或资料。
    省略时，产物保留在轨迹，等待核验后再进入终版。
    """
    slot = _current_slot.get()
    if slot is None or slot.expert != expert_id:
        raise ValueError("专家产物必须使用当前调用分配的身份")
    nodes = []
    for node in judgments:
        data = node.model_dump() if isinstance(node, JudgmentNode) else dict(node)
        data.setdefault("owner", expert_id)
        nodes.append({**data, "artifact_version": slot.version})
    result = ExpertResult(
        **slot.identity(), chat_message=chat_message, structured_artifact=structured_artifact,
        evidences=list(evidences), judgments=nodes, conflicts=list(conflicts),
        uncertainties=list(uncertainties),
    )
    slot.approved_evidence = tuple(artifact_evidence_ids)
    return result


def canonical_result(
    result: ExpertResult,
    slot: ArtifactSlot,
    usage: TokenUsage,
    *,
    known_evidence: Mapping[str, EvidenceItem],
    known_judgments: set[str],
    known_conflicts: Mapping[str, ConflictSignal],
    start_date: str,
) -> tuple[ExpertResult, tuple[str, ...]]:
    if not isinstance(result, ExpertResult) or result.expert_id != slot.expert:
        raise ValueError("注册表返回了错误的专家或结果类型")
    data = result.model_dump()
    data.update(slot.identity(), token_usage=usage.model_dump())
    source_id = result.artifact_id

    def artifact_ref(value: str | None) -> str | None:
        return slot.artifact_id if value == source_id else value

    def source_ref(value: str) -> str:
        for separator in (".", "[", "#", "/"):
            if value.startswith(source_id + separator):
                return slot.artifact_id + value[len(source_id):]
        return artifact_ref(value) or value

    def unique(existing: Mapping | set, names: set[str], identifier: str, kind: str) -> str:
        if identifier in names:
            raise ValueError(f"同一结果包含重复的{kind} ID")
        names.add(identifier)
        if identifier not in existing:
            return identifier
        candidate = f"{slot.artifact_id}.{kind}.{identifier}"
        while candidate in existing or candidate in names:
            candidate += ".1"
        return candidate

    evidence_ids = {}
    seen: set[str] = set()
    reserved_evidence = set(known_evidence) | {item.evidence_id for item in result.evidences}
    for item in data["evidences"]:
        origin = item["evidence_id"]
        item["source_ref"] = source_ref(item["source_ref"])
        known = known_evidence.get(origin)
        if known is not None and item == known.model_dump():
            if origin in seen:
                raise ValueError("同一结果包含重复的证据 ID")
            seen.add(origin)
            identifier = origin
        else:
            identifier = unique(known_evidence, seen, origin, "证据")
            while identifier != origin and identifier in reserved_evidence:
                identifier += ".1"
        reserved_evidence.add(identifier)
        evidence_ids[origin] = item["evidence_id"] = identifier

    def evidence_refs(ids: list[str]) -> list[str]:
        return [evidence_ids.get(eid, eid) for eid in ids]

    seen.clear()
    reserved_nodes = known_judgments | {node.node_id for node in result.judgments}
    for node in data["judgments"]:
        if node["owner"] != slot.expert:
            raise ValueError("判断归属须与返回结果的专家一致")
        origin = node["node_id"]
        identifier = unique(known_judgments, seen, origin, "判断")
        while identifier != origin and identifier in reserved_nodes:
            identifier += ".1"
        reserved_nodes.add(identifier)
        node.update(node_id=identifier, artifact_version=slot.version, superseded_by=None,
                    evidence_ids=evidence_refs(node["evidence_ids"]))

    seen.clear()
    reserved_conflicts = set(known_conflicts) | {conflict.conflict_id for conflict in result.conflicts}
    for conflict in data["conflicts"]:
        origin = conflict["conflict_id"]
        conflict.update(target_artifact_id=artifact_ref(conflict["target_artifact_id"]),
                        resolution_artifact_id=artifact_ref(conflict["resolution_artifact_id"]),
                        evidence_ids=evidence_refs(conflict["evidence_ids"]))
        old = known_conflicts.get(origin)
        # 同一指向和描述的重复报告留给现有冲突处理；不同问题获得新 ID。
        keys = ("code", "raised_by", "description", "target_expert", "target_artifact_id")
        if old is not None and all(getattr(old, key) == conflict[key] for key in keys):
            if origin in seen:
                raise ValueError("同一结果包含重复的冲突 ID")
            seen.add(origin)
            continue
        identifier = unique(known_conflicts, seen, origin, "冲突")
        while identifier != origin and identifier in reserved_conflicts:
            identifier += ".1"
        conflict["conflict_id"] = identifier
        reserved_conflicts.add(identifier)

    artifact = result.structured_artifact
    if isinstance(artifact, FitnessArtifact):
        for item in data["structured_artifact"]["replaced_exercises"]:
            item["evidence_ids"] = evidence_refs(item["evidence_ids"])
        days = artifact.daily_totals
    elif isinstance(artifact, NutritionArtifact):
        days = artifact.daily_plans
    else:
        days = None
    if days is not None and min(days) != start_date:
        raise ValueError("专家产物的计划窗口与画像首日不符")
    approved = slot.approved_evidence if source_id == slot.artifact_id else ()
    return ExpertResult.model_validate(data), tuple(evidence_refs(list(approved)))
