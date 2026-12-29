"""读取用户在报告校对界面确认的独立区块，不推断普通对话的含义。

这些行仍属于用户自述，不是医疗结论或原件真实性证明。未核对的 OCR
候选不会出现在这里。用户自由编辑后不再符合格式的原话仍由专家处理。
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date
from typing import TypedDict

_ACTIONS = {"体检报告（已核对）": "add", "体检报告（更正）": "correct", "体检报告（撤回）": "withdraw"}
REPORT_MEMORY = "这是我本人的报告，同意将以下已核对项目加入长期档案。"
# 手填和识别内容都要经过后端隐私检查。日期是单独解析的字段，不当作身份号码。
_IDENTIFIER = re.compile(
    r"姓名|患者|住院号|病历|证件|身份证|联系方式|电话|手机号|住址|地址|条码|"
    r"门诊号|就诊号|卡号|单号|编号|https?:|@|(?:\d[ -]?){7,}", re.I,
)


def contains_identifier(text: str) -> bool:
    # 完整的 ISO 检查日期不属于联系方式。
    return bool(_IDENTIFIER.search(re.sub(r"(?<!\d)(?:19|20)\d\d-\d\d-\d\d(?!\d)", " ", text)))


_UNKNOWN = "待核实"
_FIELDS = ("name", "date", "value", "unit", "reference")
_DATE = r"待核实|\d{4}-\d{2}-\d{2}"
_ORIGINAL = rf"原项目 (?P<original_name>[^｜\r\n]{{1,64}})｜原日期 (?P<original_date>{_DATE})"
_ROW = (
    rf"· 项目 (?P<name>[^｜\r\n]{{1,64}})｜日期 (?P<date>{_DATE})"
    r"｜结果 (?P<value>[^｜\r\n]{1,32})｜单位 (?P<unit>[^｜\r\n]{1,32})"
    r"｜参考区间 (?P<reference>[^｜\r\n]{1,64})"
)
_PATTERNS = {
    "add": re.compile(_ROW),
    "correct": re.compile(_ROW + rf"(?:｜{_ORIGINAL})?"),
    "withdraw": re.compile("· " + _ORIGINAL),
}


class ReportBlock(TypedDict):
    correction: bool
    rows: list[dict[str, str]]


def _parse_line(action: str, line: str) -> dict[str, str] | None:
    match = _PATTERNS[action].fullmatch(line.strip())
    if not match:
        return None
    row = dict.fromkeys((*_FIELDS, "original_name", "original_date"), "")
    for key, value in match.groupdict().items():
        if value is None:
            continue
        value = value.strip()
        if not value or (value == _UNKNOWN and key in ("name", "original_name", "value")):
            return None
        if value == _UNKNOWN:
            continue
        if key in ("date", "original_date"):
            try:
                date.fromisoformat(value)
            except ValueError:
                return None
        row[key] = value
    return {"action": action, **row}


def _blocks(lines: list[str]) -> Iterator[tuple[int, int, list[dict[str, str]]]]:
    """按标题和连续完整行切块。返回位置供移除历史明细，无需另写一套替换规则。"""
    i = 0
    while i < len(lines):
        start = i
        action = _ACTIONS.get(lines[i].strip())
        i += 1
        if not action:
            continue
        rows = []
        while i < len(lines) and (row := _parse_line(action, lines[i])):
            rows.append(row)
            i += 1
        if rows:
            yield start, i, rows


def parse_confirmed_row(line: str) -> dict[str, str] | None:
    """从已保存的单条校对记录读取当前五字段。用户消息须先按标题用 report_changes 解析。"""
    if not isinstance(line, str) or not line.startswith("· 项目 ") or line.splitlines() != [line]:
        return None
    row = _parse_line("correct", line)
    return {key: row[key] for key in _FIELDS} if row else None


def report_changes(text: str) -> list[dict[str, str]]:
    """按输入顺序保留 add、correct、withdraw。撤回仅指向原项目和原日期。"""
    lines = text.splitlines() if isinstance(text, str) else []
    return [row for _, _, rows in _blocks(lines) for row in rows]


def report_sources(text: str) -> Iterator[tuple[dict[str, str], str, bool]]:
    """仅紧邻授权行的同一已核对区块可新增到长期档案。不能波及同一草稿的另一份报告。"""
    lines = text.splitlines()
    for start, _, rows in _blocks(lines):
        shared = start > 0 and lines[start - 1].strip() == REPORT_MEMORY
        for index, row in enumerate(rows, start + 1):
            yield row, lines[index].strip(), shared


def without_report_rows(text: str) -> str:
    """仅去除可识别区块，保留其他用户原话、标点和换行。"""
    if not isinstance(text, str):
        return ""
    lines = text.splitlines(keepends=True)
    keep = []
    previous = 0
    for start, end, _ in _blocks(lines):
        if start > previous and lines[start - 1].strip() == REPORT_MEMORY:
            start -= 1
        keep.extend(lines[previous:start])
        previous = end
    keep.extend(lines[previous:])
    return "".join(keep).strip() if previous else text


def confirmed_report_blocks(text: str) -> list[ReportBlock]:
    """五字段只读投影。需要整合历史时使用 report_changes 保留更新对象与撤回。"""
    blocks: list[ReportBlock] = []
    lines = text.splitlines() if isinstance(text, str) else []
    for _, _, rows in _blocks(lines):
        action = rows[0]["action"]
        if action == "withdraw":
            continue
        blocks.append({
            "correction": action == "correct",
            "rows": [{key: row[key] for key in _FIELDS} for row in rows],
        })
    return blocks


def parse_confirmed_report(text: str) -> list[dict[str, str]]:
    """返回 name、date、value、unit、reference，未知字段为空字符串。"""
    return [row for block in confirmed_report_blocks(text) for row in block["rows"]]


def is_report_correction(text: str) -> bool:
    return any(row["action"] != "add" for row in report_changes(text))
