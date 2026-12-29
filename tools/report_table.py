"""将本机读出的文字框还原为候选表格。只做版面、格式和隐私过滤。

不从档案、常见区间或专业资料推测任何字段。所有候选需由用户在原件上
核对，页面只接收所需字段和位置，不回传 OCR 全文。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
from statistics import median
import unicodedata


@dataclass(frozen=True, slots=True)
class Cell:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    score: float = 1.0
    slope: float = 0.0

    @property
    def height(self) -> float:
        return max(1.0, self.bottom - self.top)


def _lines(cells: list[Cell]) -> list[list[Cell]]:
    # 沿文字框中线估计轻微拍照倾斜，坐标依旧对应原件。
    slopes = [c.slope for c in cells if c.right - c.left > 2 * c.height and abs(c.slope) < 0.2]
    slope = median(slopes or [0.0])

    def midpoint(cell: Cell) -> float:
        return (cell.top + cell.bottom - (cell.left + cell.right) * slope) * 0.5

    lines: list[list[Cell]] = []
    for cell in sorted(cells, key=midpoint):
        if not cell.text.strip():
            continue
        previous = lines[-1][0] if lines else None
        if previous is None or midpoint(cell) - midpoint(previous) > max(previous.height, cell.height) * 0.55:
            lines.append([])
        lines[-1].append(cell)
    for line in lines:
        line.sort(key=lambda cell: cell.left)
    return lines


def _line_text(line: list[Cell]) -> str:
    words: list[str] = []
    for idx, cell in enumerate(line):
        if idx and cell.left - line[idx-1].right > min(cell.height, line[idx-1].height) * 0.2:
            words.append(" ")
        words.append(cell.text.strip())
    return "".join(words).translate(_PUNCT).strip()


# 仅规范全角字母、数字、标点。NFKC 会把 10⁹/L 转成 109/L，故保留上下标。
_PUNCT = str.maketrans({
    **{chr(i): unicodedata.normalize("NFKC", chr(i)) for i in range(0xFF01, 0xFF5F)},
    "\u3000": " ", "。": ".", "﹤": "<", "﹥": ">", "−": "-",
})
_ID = re.compile(
    r"姓名|名字|患者|病人|受检者|性别|年龄|出生|生日|住址|地址|电话|手机|联系|身份证|证件|"
    r"门诊|住院|床号|病历|编号|卡号|单号|条码|流水|样本号|标本号|科室|送检|医院|中心|医师|医生|"
    r"签名|审核|报告人|检验者|操作员|编号|就诊|工作单位|费用|https?[:/]|@|"
    r"\d{7,}|(?:\d[ -]?){10,}|patient|tel\b|name\b|phone|birth|address|(?:^|\s)id\b",
    re.I,
)
_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})(?!\d)")
_DATE_LABEL = re.compile(r"(?:体检|检查|采样|采集|采血|检测|检验|报告|化验|取样|出具)(?:日期|时间|日)?|日期|Date", re.I)
_HEADER = re.compile(r"检验项目|项目名称|项目|检测项|指标|分析物|(?:name|test)\b", re.I)
_HEADER_VALUE = re.compile(r"结果|测定值|实测|参考|单位|数值|result|range|unit", re.I)
_SERIAL = re.compile(r"^(?:[序第]?\d{1,3}(?:[.、)）]\s*|\s+)|[★☆*#·•\s]+)")
_MARK = r"[↑↓⇧⇩▲▼△▽↗↘*]"
_NUMBER = r"[+-]?(?:\d{1,6}(?:\.\d{1,8})?|\.\d{1,8})(?:[eE][+-]?\d{1,2})?"
_INEQ = r"(?:<=|>=|[<>≤≥])"
_VALUE = rf"(?:{_INEQ}\s*)?{_NUMBER}(?:\s*/\s*\d{{1,3}})?|(?:弱)?(?:阴性|阳性|未检出|正常|异常)|[+-]{{1,4}}"
_OBSERVATION = re.compile(
    rf"^(?P<name>.{{1,64}}?)\s*(?:[:=]|\s|{_MARK})+\s*(?P<value>{_VALUE})(?![\d.])"
    rf"(?P<rest>.*)$", re.I,
)
_JOINED = re.compile(
    rf"^(?P<name>[\u3400-\u9fffA-Za-z()α-ωβ\- ]{{2,42}})(?P<value>{_VALUE})(?![\d.])"
    rf"(?P<rest>.*)$", re.I,
)
_REFERENCE = re.compile(
    rf"(?:{_NUMBER}\s*(?:--?|~|～|〜|～|至|—|–|一|－)\s*{_NUMBER}|{_INEQ}\s*{_NUMBER}"
    r"|(?:弱)?(?:阴性|阳性|未检出|正常))"
)
_UNIT = re.compile(
    r"(?:[x×*]?\s*10(?:\^|\*\*)?[⁰¹²³⁴⁵⁶⁷⁸⁹\d]{1,2}\s*/\s*[lL]"
    r"|(?:[a-zA-Zμµ%‰℃°²³]+[/·.×]?[a-zA-Zμµ%‰℃°²³]+(?:/[a-zA-Zμµ%‰℃°²³]+)?)"
    r"|[%‰℃]|次/分(?:钟)?|个/μ[Ll]|岁|[LlUugm])", re.I,
)
_FLAGS = re.compile(rf"(?:^|\s)(?:H{{1,2}}|L{{1,2}}|高|低|偏高|偏低)(?=\s|$)")
_NAME_SHAPE = re.compile(r"[\u3400-\u9fffA-Za-z0-9α-ωΑ-Ωμµ()（）_\-–+/·、.,%#\s]+")
_MAX_ROWS = 100
_COLUMNS = {
    "name": re.compile(r"(?:检查|检验|检测|化验|测定)?项目(?:名称)?|检测项|指标|分析物|名称|(?:test)?name|test", re.I),
    "value": re.compile(r"(?:检查|检验|检测|化验|测定)?结果|(?:实测|测定|检测|数)值|实测|result|value", re.I),
    "unit": re.compile(r"(?:计量)?单位|units?", re.I),
    "reference": re.compile(r"(?:参考|正常)(?:值|范围|区间|值范围)?|(?:reference)?range|reference", re.I),
    "date": re.compile(r"(?:检查|检测|化验|检验|采样|报告)?(?:日期|时间)|date", re.I),
}


def _date(text: str) -> str:
    # 仅接受有来源标签的日期，忽略生日和无法消歧的多日期行。
    if re.search(r"出生|生日|birth", text, re.I):
        return ""
    matches = list(_DATE.finditer(text))
    if len(matches) != 1 or not _DATE_LABEL.search(text[:matches[0].start()]):
        return ""
    try:
        return date(*map(int, matches[0].groups())).isoformat()
    except ValueError:
        return ""


def _candidate(text: str, in_table: bool) -> tuple[dict[str, str], bool] | None:
    if not 2 <= len(text) <= 220 or _ID.search(text) or _DATE.search(text):
        return None
    text = _SERIAL.sub("", text).strip()
    match = _OBSERVATION.fullmatch(text) or _JOINED.fullmatch(text)
    if not match:
        return None
    name = match["name"].strip(" :#*")
    if (not _NAME_SHAPE.fullmatch(name) or not re.search(r"[a-zA-Z\u3400-\u9fff]", name)
            or _HEADER_VALUE.search(name) or _DATE_LABEL.search(name)):
        return None
    value = re.sub(r"\s+", "", match["value"])
    rest = _FLAGS.sub(" ", re.sub(_MARK, " ", match["rest"])).strip(" :")
    if rest.startswith((".", ",")) or re.match(r"(?:--?|~|～|〜|至|—|–|一)\s*\d", rest):
        return None
    refs = list(_REFERENCE.finditer(rest))
    ref = refs[0].group() if len(refs) == 1 else ""
    if ref:
        rest = (rest[:refs[0].start()] + " " + rest[refs[0].end():]).strip()
    rest = re.sub(r"(?:参考(?:值|范围|区间)?|单位)\s*[:=]?\s*", " ", rest).strip()
    unit = re.sub(r"\s+", "", rest) if _UNIT.fullmatch(rest) else ""
    if (not unit and not ref and not in_table) or len(unit) > 32 or len(ref) > 64:
        return None
    if len(name) < 2 and not (unit or ref):
        return None
    # 无法归属到约定栏位的尾部文字只提示用户回看原件，绝不透传。
    uncertain = bool((rest and not unit) or len(refs) > 1)
    return {"name": name, "value": value, "unit": unit, "reference": ref}, uncertain


def _groups(line: list[Cell]) -> list[list[Cell]]:
    """PDF 文字层通常一字一框；OCR 通常一词一框。先拼近邻，再按表头位置分栏。"""
    groups: list[list[Cell]] = []
    for cell in line:
        if not groups or cell.left - groups[-1][-1].right > cell.height * .55:
            groups.append([])
        groups[-1].append(cell)
    return groups


def _region(cells: list[Cell], width: int, height: int) -> list[float]:
    left = max(0, min(c.left for c in cells) / width)
    right = min(1, max(c.right for c in cells) / width)
    top = max(0, min(c.top for c in cells) / height)
    bottom = min(1, max(c.bottom for c in cells) / height)
    return [round(x, 5) for x in (left, top, max(0, right-left), max(0, bottom-top))]


def _columns(line: list[Cell]) -> list[tuple[str, float, float]]:
    result = []
    for group in _groups(line):
        heading = re.sub(r"\s+", "", _line_text(group))
        field = next((key for key, pattern in _COLUMNS.items() if pattern.fullmatch(heading)), "")
        result.append((field, group[0].left, group[-1].right))
    fields = [key for key, _, _ in result if key]
    return result if {"name", "value"} <= set(fields) and len(set(fields)) == len(fields) else []


def _by_column(line: list[Cell], columns: list[tuple[str, float, float]]):
    """参考栏和结果栏独立校验。缺结果、跨列、重复表头均不能退回取第一个数字。"""
    parts = {key: [] for key, _, _ in columns if key}
    for group in _groups(line):
        left, right = group[0].left, group[-1].right
        # 有的报告左对齐，有的居中。整词分配，不能把长单位拆到参考栏。
        key, _, _ = min(columns, key=lambda col: min(
            abs(left-col[1]), abs((left+right-col[1]-col[2])/2)))
        if key:
            parts[key].extend(group)
    text = {key: _line_text(group) for key, group in parts.items()}
    if any(_ID.search(v) for v in text.values()):
        return None
    name = _SERIAL.sub("", text["name"]).strip(" :#*")
    if (not _NAME_SHAPE.fullmatch(name) or len(name) > 64 or not re.search(r"[a-zA-Z\u3400-\u9fff]", name)
            or re.search(r"日期|时间|date", name, re.I) or _HEADER_VALUE.search(name)):
        return None
    value = _FLAGS.sub(" ", re.sub(_MARK, " ", text["value"])).strip()
    if not re.fullmatch(_VALUE, value, re.I) or len(value) > 32:
        return None
    unit = re.sub(r"\s+", "", text.get("unit", ""))
    ref = text.get("reference", "")
    row = {
        "name": name, "value": re.sub(r"\s+", "", value),
        "unit": unit if len(unit) <= 32 and _UNIT.fullmatch(unit) else "",
        "reference": ref if len(ref) <= 64 and _REFERENCE.fullmatch(ref) else "",
    }
    if "date" in text:
        row["date"] = _date("日期 " + text["date"])
    uncertain = any(text[k] and not row[k] for k in text)
    return row, uncertain, parts


def read_table(cells: list[Cell], width: int, height: int) -> dict:
    lines = [(line, _line_text(line)) for line in _lines(cells)]
    dates = {d for _, text in lines if (d := _date(text))}
    report_date = next(iter(dates)) if len(dates) == 1 else ""
    date_box = next((_region(group, width, height) for line, text in lines
                     if report_date and _date(text) == report_date
                     for group in _groups(line) if _DATE.search(_line_text(group))), None)
    rows: list[dict] = []
    warnings: list[str] = []
    if len(dates) > 1:
        warnings.append("本页有多个日期，请分别核对检查日期。")
    in_table = blocked = False
    columns = []
    for line, text in lines:
        if _HEADER.search(text) and _HEADER_VALUE.search(text):
            in_table = True
            columns = _columns(line)
            # 只有整行文字而无法分栏时，不猜参考值在前的版式、行内日期或多列结果。
            result = re.search(r"结果|测定值|实测|数值|result", text, re.I)
            blocked = not columns and (not result or bool(
                re.search(r"参考|区间|范围|range|日期|date", text[:result.start()], re.I)
                or re.search(r"结果|result|日期|date", text[result.end():], re.I)))
            if blocked and "表头列位无法确认，请对照原件补录。" not in warnings:
                warnings.append("表头列位无法确认，请对照原件补录。")
            continue
        if blocked:
            continue
        regions = {}
        if columns:
            parsed = _by_column(line, columns)
            if not parsed:
                continue
            row, uncertain, parts = parsed
            regions = {key: _region(group, width, height) for key, group in parts.items() if group}
        else:
            parsed = _candidate(text, in_table)
            if not parsed:
                continue
            row, uncertain = parsed
        if "date" not in row:
            row["date"] = report_date
            if date_box:
                regions["date"] = date_box
        if len(rows) >= _MAX_ROWS:
            warnings.append("本页仅列出前 100 项候选，未列出的项目可手动补充。")
            break
        score = min(float(c.score) for c in line)
        rows.append({
            **row, "region": _region(line, width, height), "regions": regions,
            "uncertain": uncertain or score < 0.90,
        })
    return {"rows": rows, "date": report_date, "warnings": warnings}
