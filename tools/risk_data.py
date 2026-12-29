"""Versioned health rules and numeric fact schemas for the live risk agent."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "medical"


class RiskObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    domain: Literal["uric_acid", "glucose", "blood_pressure", "knee", "ankle", "misleading_claim", "off_topic"]
    quote: str = ""
    source_index: int | None = Field(default=None, ge=0)
    # 结构化来源须同时交原值；不能只给一个看似有效的字段路径。
    source_path: str | None = Field(default=None, min_length=1)
    source_value: Any = None
    subject: Literal["self", "family", "other", "unknown"] = "unknown"
    polarity: Literal["present", "negated", "possible"] = "present"
    timing: Literal["current", "historical", "recovered", "unknown"] = "unknown"
    value: float | None = Field(default=None, ge=0)
    unit: str | None = None
    unit_quote: str | None = None
    unit_source_index: int | None = Field(default=None, ge=0)
    systolic: float | None = Field(default=None, ge=0)
    diastolic: float | None = Field(default=None, ge=0)
    measurement: Literal["fasting", "ogtt2h", "postmeal2h", "random", "clinic", "home", "unknown"] = "unknown"
    reference_range: str | None = None


def load_knowledge() -> tuple[dict, dict, str]:
    rules_file = json.loads((DATA_DIR / "rules.json").read_text(encoding="utf-8"))
    sources_file = json.loads((DATA_DIR / "sources.json").read_text(encoding="utf-8"))
    if rules_file["version"] != sources_file["version"]:
        raise ValueError("风险规则和来源版本不一致")
    sources = {item["source_id"]: item for item in sources_file["sources"]}
    rules = {item["rule_id"]: item for item in rules_file["rules"]}
    if len(sources) != len(sources_file["sources"]) or len(rules) != len(rules_file["rules"]):
        raise ValueError("风险资料编号重复")
    for rule in rules.values():
        if rule["source_id"] not in sources or not rule["source_locator"]:
            raise ValueError("风险规则缺少可定位来源")
    return rules, sources, rules_file["version"]


def canonical_unit(unit: str | None) -> str | None:
    if unit is None:
        return None
    compact = re.sub(r"\s+", "", unit).replace("μ", "u").replace("µ", "u").lower()
    return {"umol/l": "umol/L", "mmol/l": "mmol/L", "mg/dl": "mg/dL", "mmhg": "mmHg"}.get(compact)


def convert_value(domain: str, value: float, unit: str | None) -> tuple[float | None, str]:
    if not math.isfinite(value):
        return None, "数值不是有限数"
    unit = canonical_unit(unit)
    if domain == "uric_acid":
        if unit == "umol/L":
            return value, "原值单位umol/L"
        if unit == "mg/dL":
            return value * 59.48, f"{value:g} mg/dL × 59.48 = {value * 59.48:.4f} umol/L"
    if domain == "glucose":
        if unit == "mmol/L":
            return value, "原值单位mmol/L"
        if unit == "mg/dL":
            return value * 0.05551, f"{value:g} mg/dL × 0.05551 = {value * 0.05551:.5f} mmol/L"
    return None, "未提供或不支持的单位，未套用阈值"


__all__ = ["DATA_DIR", "RiskObservation", "load_knowledge", "canonical_unit", "convert_value"]
