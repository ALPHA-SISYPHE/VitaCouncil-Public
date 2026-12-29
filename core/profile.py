"""用户画像整理与运行中补丁。

职责边界（协议第 2 节、分工 A 第三节）：
- 保留用户原话，把「明确事实」「用户偏好」「未确认信息」分开保存，默认假设不冒充用户确认。
- 补齐规划首日：显式给出的优先，否则用本地日期。补齐属于引擎假设，同时记入未确认信息。
- 补丁遵循协议：只替换所列字段，显式 null 清空标量，空列表清空列表，未列字段保留。
- 不做医学推理，也不替专家判断风险或营养。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from pydantic import ValidationError

from core.schemas import ProfilePatch, UserHealthProfile

_LIST_FIELDS = {
    "health_flags", "labs", "medications", "dietary_preferences", "fixed_schedule",
    "goals", "constraints",
}
_BUDGET = re.compile(
    r"^(?:每天(?:的)?(?:饮食)?(?:餐费|预算)|(?:每日)?(?:饮食)?预算|餐费)"
    r"\s*(?:上限)?\s*(?:改成|改为|降到|提高到|调到|设为|为|是|不超过)?"
    r"\s*(?:人民币\s*)?([0-9]+(?:\.[0-9]{1,2})?)\s*元[。！!]?$"
)
_RELATIVE = re.compile(r"^(明天|后天)起连续\s*([1-7])\s*天")


def change_window(text: str, anchor: str | None) -> dict[str, str] | None:
    """依协议用规划首日解释补充条件中的相对区间，不改用户引文和原始补丁。"""
    relative = _RELATIVE.match(text.strip())
    if not relative or not anchor:
        return None
    offset = 1 if relative.group(1) == "明天" else 2
    try:
        first = date.fromisoformat(anchor) + timedelta(days=offset)
        last = first + timedelta(days=int(relative.group(2)) - 1)
    except OverflowError:
        return None
    return {"start": first.isoformat(), "end": last.isoformat()}


class ProfilePatchError(ValueError):
    """补丁与当前画像冲突，例如把规划首日改成无法覆盖七日窗口的日期。"""


def local_today() -> date:
    """会话当天。测试可替换，避免依赖真实时钟。"""
    return date.today()


def _build_profile(data: Mapping[str, Any]) -> UserHealthProfile:
    try:
        return UserHealthProfile.model_validate(dict(data))
    except ValidationError as exc:
        raise ProfilePatchError(f"画像字段不合法：{exc.errors()[0]['msg']}") from None


@dataclass
class ProfileManager:
    """一次会话的画像。raw_text 始终保留原始表达，补丁原话另行记入变更记录。"""

    profile: UserHealthProfile
    submitted: set[str] = field(default_factory=set)
    entry_attempted: bool = False
    assumptions: list[str] = field(default_factory=list)
    change_scope: dict | None = None
    # 插话和澄清的任务提案与画像事实分开。仅在消费相应队列项时才允许应用。
    team_scope: dict | None = None
    question: dict | None = None
    invalid_scope: bool = False

    @classmethod
    def start(cls, profile: UserHealthProfile, *, today: date | None = None) -> ProfileManager:
        initial = profile.model_copy(deep=True)
        for key in ("entry_provenance", "entry_evidence"):
            if initial.model_extra:
                initial.model_extra.pop(key, None)
        manager = cls(profile=initial, submitted=set(profile.model_fields_set))
        manager._ensure_start_date(today)
        from core.report_state import apply_report
        updated = apply_report(manager.profile, initial.raw_text)
        if updated is not manager.profile:
            manager.profile = updated
            manager.submitted.update({"labs", "constraints"})
        return manager

    def _ensure_start_date(self, today: date | None) -> None:
        if self.profile.plan_start_date is not None:
            return
        stamp = (today or local_today()).isoformat()
        data = self.profile.model_dump()
        data["plan_start_date"] = stamp
        self.profile = _build_profile(data)
        self.assumptions.append(f"未指定规划首日，按会话当天 {stamp} 起算")

    def _raw(self) -> dict[str, Any]:
        """除 raw_text 外的全部字段，供打补丁后整体重建画像。"""
        data = self.profile.model_dump()
        data.pop("raw_text", None)
        return data

    @property
    def facts(self) -> dict[str, Any]:
        """用户提供或引擎整理出的确定信息，不含量表默认值。"""
        return {k: v for k, v in self.profile.model_dump().items()
                if k in UserHealthProfile.model_fields and k != "raw_text" and v is not None and v != []
                and (k != "plan_start_date" or not self.assumptions)}

    @property
    def preferences(self) -> list[str]:
        return list(self.profile.dietary_preferences)

    @property
    def unconfirmed(self) -> list[str]:
        """未确认信息：引擎补齐的假设，以及用户未给出、专家可能需要核实的缺口。"""
        missing = [f"{name} 未提供" for name, value in (
            ("年龄", self.profile.age), ("身高", self.profile.height_cm),
            ("体重", self.profile.weight_kg), ("每日预算", self.profile.daily_budget_rmb),
        ) if value is None]
        if not self.profile.labs:
            missing.append("未提供检验资料，相关结论须标注待核实")
        return [*self.assumptions, *missing]

    def summary(self) -> dict[str, Any]:
        """给专家和页面读取的画像摘要，原话与假设都在其中。"""
        return {
            "raw_text": self.profile.raw_text,
            "facts": self.facts,
            "preferences": self.preferences,
            "unconfirmed": self.unconfirmed,
        }

    def apply_patch(self, patch: ProfilePatch | Mapping[str, Any] | None) -> UserHealthProfile:
        """按协议替换所列字段，返回新画像；未列字段一律保留。

        显式 null 清空标量，清单字段整项替换（[] 即清空），数值 0 照常写入。
        """
        if patch is None:
            return self.profile.model_copy(deep=True)
        if isinstance(patch, Mapping):
            patch = ProfilePatch.model_validate(dict(patch))
        self.validate_patch(patch)
        data = self._raw()
        for name in patch.model_fields_set:
            value = getattr(patch, name)
            # 现有执行层将清单 null 作为清空；轨迹中的原补丁仍为 null。
            data[name] = [] if name in _LIST_FIELDS and value is None else value
        self.profile = _build_profile({**data, "raw_text": self.profile.raw_text})
        self.submitted.update(patch.model_fields_set)
        return self.profile.model_copy(deep=True)

    def validate_patch(self, patch: ProfilePatch | None) -> None:
        if (patch is not None and "plan_days" in patch.model_fields_set
                and patch.plan_days != self.profile.plan_days):
            raise ProfilePatchError("运行中不改变计划周期，请在本轮结束后指定新范围")
        if (patch is not None and "plan_start_date" in patch.model_fields_set
                and patch.plan_start_date != self.profile.plan_start_date):
            raise ProfilePatchError("会话运行中不改变规划首日")

    def incremental_patch(self, text: str, facts: dict) -> ProfilePatch:
        """Merge newly grounded values, retaining unrelated measurements and commitments."""
        fallback = self.patch_from_text(text)
        data = fallback.model_dump(exclude_unset=True)
        notes = data.get("constraints", list(self.profile.constraints))
        if not any(note == text or note.endswith("｜" + text) for note in notes):
            notes.append(text)
        data["constraints"] = notes
        for field, value in facts.items():
            if field == "constraints":
                continue
            if field == "labs":
                names = {lab.name.casefold() for lab in value}
                value = [lab for lab in self.profile.labs if lab.name.casefold() not in names] + value
            elif field == "fixed_schedule":
                keys = {(s.date or s.day_of_week, s.label) for s in value}
                value = [s for s in self.profile.fixed_schedule if (s.date or s.day_of_week, s.label) not in keys] + value
            elif field in _LIST_FIELDS:
                value = list(dict.fromkeys([*getattr(self.profile, field), *value]))
            data[field] = value
        return ProfilePatch.model_validate(data)

    def patch_from_text(self, text: str) -> ProfilePatch:
        """仅抽取确定的预算；其他条件保留原话并可随画像传给专家。"""
        stripped = text.strip()
        budget = _BUDGET.fullmatch(stripped)
        if budget:
            amount = float(budget.group(1))
            if math.isfinite(amount):
                return ProfilePatch(daily_budget_rmb=amount)
        note = text
        if window := change_window(text, self.profile.plan_start_date):
            note = f"{window['start']} 至 {window['end']}｜{text}"
        return ProfilePatch(constraints=[*self.profile.constraints, note])

    def check_start_date(self, profile: UserHealthProfile) -> None:
        """A 对照规划首日核对同一批次的七日窗口（协议第 3 节末）。"""
        if profile.plan_start_date is None or self.profile.plan_start_date is None:
            return
        if profile.plan_start_date != self.profile.plan_start_date:
            raise ProfilePatchError("会话运行中不改变规划首日")


def diff_profiles(before: UserHealthProfile, after: UserHealthProfile) -> list[str]:
    """列出发生变化的字段，用于变更记录与页面提示。"""
    changed = []
    before_data, after_data = before.model_dump(), after.model_dump()
    for name in sorted(set(before_data) | set(after_data)):
        if before_data.get(name) != after_data.get(name):
            changed.append(name)
    return changed


def parse_start_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


AssumptionSource = Callable[[], date]  # 便于测试替换“会话当天”
