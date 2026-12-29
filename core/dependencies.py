"""Compare dependency paths declared by judgments."""

from __future__ import annotations

import re

_MISSING = object()


def at_path(data, path: str):
    for key in re.sub(r"\[([0-9]+)\]", r".\1", path).split("."):
        if not key:
            continue
        if isinstance(data, dict):
            data = data.get(key, _MISSING)
        elif isinstance(data, list) and key.isascii() and key.isdecimal() and len(key) <= 9 and int(key) < len(data):
            data = data[int(key)]
        else:
            return _MISSING
    return data


def profile_dependency_changed(path: str, before: dict, after: dict) -> bool:
    if path.startswith("health_flags."):
        flag = path.split(".", 1)[1]
        return (flag in before["health_flags"]) != (flag in after["health_flags"])
    return at_path(before, path) != at_path(after, path)



def artifact_dependency_changed(owner: str, path: str, before: dict, after: dict) -> bool:
    """Ignore order in protocol risk sets, keeping ordered dates, meals and slots."""
    old, new = at_path(before, path), at_path(after, path)
    risk_sets = {"risk_flags", "redlines", "contraindicated_foods", "contraindicated_movements",
                 "uncertainty_clinic_list"}
    if owner == "risk_auditor" and path in risk_sets and isinstance(old, list) and isinstance(new, list):
        return set(old) != set(new)
    return old != new


def same_verified_restrictions(previous, current) -> bool:
    """A new risk version may only rename evidence. Compare the actual sources."""
    def resolved(result):
        metadata = result.structured_artifact.assessment_metadata
        evidence = {e.evidence_id: e.model_dump(exclude={"evidence_id"})
                    for e in result.evidences if e.verification_status == "VERIFIED"}
        rows = []
        for row in metadata["restrictions"]:
            ids = row["evidence_ids"]
            if not isinstance(ids, list) or not ids:
                raise ValueError("missing restriction evidence")
            rows.append({**row, "evidence_ids": [evidence[key] for key in ids]})
        return rows

    try:
        return resolved(previous) == resolved(current)
    except (KeyError, AttributeError, TypeError, ValueError):
        return False
