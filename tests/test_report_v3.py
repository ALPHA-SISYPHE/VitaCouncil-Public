"""仅用合成表格检验列位置、日期来源和复读，不对样本数字作医学判断。"""
from __future__ import annotations

from scripts.report_samples import text_pdf
from tests.test_v2_report_input import _client, _URL, _HEADERS
from tools import report_extract
from tools.report_table import Cell, read_table


def table(*lines, as_pdf=False):
    cells = []
    for i, words in enumerate(lines):
        top = 10 + i*32
        for j, word in enumerate(words):
            left = 10 + 170*j
            if as_pdf:
                cells.extend(Cell(c, left+k*10, top, left+(k+1)*10, top+20) for k,c in enumerate(word))
            elif word:
                cells.append(Cell(word, left, top, left+len(word)*10, top+20))
    return read_table(cells, 1000, len(lines)*32+20)


def test_reordered_columns_preserve_numeric_names_and_dates_never_use_range_as_result():
    for chars in (False,True):
        result = table(
            ("出生日期", "1990-01-01", "电话", "000 0000 0000"),
            ("检查项目","参考范围","检测日期","单位","结果"),
            ("维生素B12","100-180","2026-12-11","µmol/L","126↑"),
            ("白细胞计数","3.0~5.0","2026年12月9日","10⁹/L","4.3"),
            ("参考被误认","2.5-8.8","2026-12-11","U/L",""),
            ("姓名合成","1.2-3.4","2026-12-11","g/L","2.1"),
            as_pdf=chars,
        )
        assert len(result["rows"]) == 2
        a,b = result["rows"]
        assert [a[k] for k in ("name","value","unit","date","reference")] == [
            "维生素B12","126","µmol/L","2026-12-11","100-180"]
        assert [b[k] for k in ("name","value","unit","date","reference")] == [
            "白细胞计数","4.3","10⁹/L","2026-12-09","3.0~5.0"]
        assert a["regions"]["value"][0] > a["regions"]["reference"][0]
        assert all(0 <= v <= 1 for row in (a,b) for box in row["regions"].values() for v in box)
        assert not result["date"] and "合成" not in str(result) and "000 0000" not in str(result)


def test_missing_columns_do_not_shift_and_row_date_does_not_inherit_unrelated_report_date():
    result = table(
        ("报告日期", "2026-12-25"),
        ("项目","日期","结果","参考区间","单位"),
        ("检测甲","2026-02-31","<0.2","<1.5",""),
        ("检测乙","","阴性","阴性",""),
        ("检测丙","2026-12-23","1.62","","7/6"),
        ("检测丁","2026-12-19","","<1.70","mmol/L"),
    )
    a,b,c = result["rows"]
    assert (a["value"],a["date"],a["unit"],a["reference"]) == ("<0.2","","","<1.5")
    assert a["uncertain"]
    assert (b["value"],b["reference"],b["date"]) == ("阴性","阴性","")
    assert (c["value"],c["unit"],c["reference"],c["date"]) == ("1.62","","","2026-12-23")
    assert c["uncertain"] and "7/6" not in str(result)


def test_single_text_box_with_reversed_header_is_not_read_as_a_result():
    result = table(("项目 参考区间 结果 单位",), ("检测甲 1.4-3.5 2.9 mmol/L",))
    assert not result["rows"] and result["warnings"]
    assert not table(("检测乙 3.20-5.20 mmol/L",))["rows"]


def test_pdf_partial_text_layer_can_be_explicitly_reread_as_image(monkeypatch):
    calls = []
    def pixels(image):
        calls.append(image.size)
        return [Cell("扫描行 17 U/L 12-20", 20, 30, 500, 56)]
    monkeypatch.setattr(report_extract,"_recognize",pixels)
    with _client() as c:
        page = c.post(_URL,headers=_HEADERS,content=text_pdf()).json()
        assert page["method"] == "pdf-text" and not calls
        assert all("regions" in row and "date" in row["regions"] for row in page["rows"])
        other = c.post(_URL+"?page=1&ocr=true",headers=_HEADERS,content=text_pdf())
        assert other.status_code == 200 and "no-store" in other.headers["cache-control"]
        assert other.json()["method"] == "ocr" and len(calls) == 1
        assert [row["name"] for row in other.json()["rows"]] == ["扫描行"]
