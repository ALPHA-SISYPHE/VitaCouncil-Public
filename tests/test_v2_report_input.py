"""本机报告测试。样本是本项目生成的排版夹具，非医学资料或真实用户信息。"""
from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
import socket

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageFilter

from api.report import router
from scripts.report_samples import DATE, ROWS, photograph, scanned_pdf, screenshot, text_pdf
from tools import report_extract as extractor
from tools.report_table import Cell, read_table
from tools.report_text import (
    confirmed_report_blocks, is_report_correction, parse_confirmed_report, parse_confirmed_row,
    report_changes, without_report_rows,
)


def _client(ip="127.0.0.1"):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, client=(ip, 54321), base_url="http://127.0.0.1:8088")


_URL = "/api/reports/extract"
_HEADERS = {"content-type": "application/octet-stream", "origin": "http://127.0.0.1:8088"}
_LINE = "· 项目 空腹血糖｜日期 2026-12-15｜结果 5.62｜单位 mmol/L｜参考区间 3.90–6.10"
_FIRST = "体检报告（已核对）\n" + _LINE
_REPLACE = "体检报告（更正）\n" + _LINE + "｜原项目 葡萄糖｜原日期 待核实"
_WITHDRAW = "体检报告（撤回）\n· 原项目 尿酸｜原日期 2026-12-13"


def test_report_protocol_excludes_informal_speech_and_preserves_user_text():
    raw = "我只是提到体检报告（更正），还没改。\n" + _LINE
    assert not is_report_correction(raw)
    assert not report_changes(raw)
    assert without_report_rows(raw) == raw
    text = "帮我看一下\n" + _FIRST + "\n" + _REPLACE + "\n" + _WITHDRAW + "\n最近怎么安排？"
    assert is_report_correction(text)
    assert [c["action"] for c in report_changes(text)] == ["add", "correct", "withdraw"]
    assert [b["correction"] for b in confirmed_report_blocks(text)] == [False, True]
    assert report_changes(text)[1]["original_name"] == "葡萄糖"
    assert report_changes(text)[1]["original_date"] == ""
    assert report_changes(text)[2]["original_date"] == "2026-12-13"
    assert report_changes(text)[2]["value"] == ""
    assert parse_confirmed_report(text) == [
        {"name": "空腹血糖", "date": DATE, "value": "5.62", "unit": "mmol/L", "reference": "3.90–6.10"}
    ] * 2
    assert without_report_rows(text) == "帮我看一下\n最近怎么安排？"


def test_stored_single_row_requires_an_exact_match_and_excludes_prior_identity():
    current, = parse_confirmed_report(_FIRST)
    assert parse_confirmed_row(_LINE) == parse_confirmed_row(_REPLACE.splitlines()[1]) == current
    for invalid in (_FIRST, _WITHDRAW.splitlines()[1], _LINE + "\n", _LINE + "\u2028" + _LINE,
                    _LINE.replace(DATE, "2026-02-31"), "任意描述" + _LINE):
        assert parse_confirmed_row(invalid) is None


def test_report_protocol_unknown_fields_are_not_invented():
    text = _FIRST.replace("mmol/L", "待核实").replace("3.90–6.10", "待核实").replace(DATE, "待核实")
    assert parse_confirmed_report(text)[0] == {
        "name": "空腹血糖", "value": "5.62", "date": "", "unit": "", "reference": "",
    }
    assert without_report_rows(text) == ""
    for modified in (_FIRST.replace(DATE, "2026-02-31"), text.replace("5.62", "待核实"),
                     _REPLACE.replace("原日期", "来源"), _FIRST + "｜附注 未核实"):
        assert not parse_confirmed_report(modified)
        assert without_report_rows(modified) == modified


def _read(*lines: str):
    cells = [Cell(text, 10, i * 30, 600, i * 30 + 20) for i, text in enumerate(lines)]
    return read_table(cells, 620, len(lines) * 30)


@pytest.mark.parametrize("line,expected", [
    ("1. 空腹血糖 5.62 mmol/L 3.90–6.10", ("空腹血糖", "5.62", "mmol/L", "3.90–6.10")),
    ("甘油三酯 1.85 ↑ mmol/L <1.70", ("甘油三酯", "1.85", "mmol/L", "<1.70")),
    ("总胆固醇 6.3 H 0.0-5.60 mmol/L", ("总胆固醇", "6.3", "mmol/L", "0.0-5.60")),
    ("白细胞计数 4.36 10⁹/L 3.50–9.50", ("白细胞计数", "4.36", "10⁹/L", "3.50–9.50")),
    ("尿酸 ４２８ μmol/L 208-428", ("尿酸", "428", "μmol/L", "208-428")),
    ("C反应蛋白 <0.2 mg/L <10", ("C反应蛋白", "<0.2", "mg/L", "<10")),
    ("血压 130/80 mmHg", ("血压", "130/80", "mmHg", "")),
    ("尿蛋白 阴性 阴性", ("尿蛋白", "阴性", "", "阴性")),
    ("总胆固醇5.30mmol/L3.0-6.0", ("总胆固醇", "5.30", "mmol/L", "3.0-6.0")),
])
def test_table_candidates_preserve_nonstandard_units_ranges_and_symbols(line, expected):
    result = _read("出生日期 1990-01-01", "报告日期 2026年12月15日", line)
    row, = result["rows"]
    assert tuple(row[key] for key in ("name", "value", "unit", "reference")) == expected
    assert row["date"] == DATE


def test_no_identity_or_guesstimated_date_and_questionable_fields_are_marked():
    result = _read(
        "姓名 合成样本", "电话 12345678901", "检查日期 2026-11-15", "报告日期 2026-11-17",
        "项目 结果 单位 参考区间", "编号 1234567", "年龄 43 岁", "血红蛋白 146 7/6 130-175",
    )
    assert not result["date"] and len(result["warnings"]) == 1
    row, = result["rows"]
    assert row["name"] == "血红蛋白" and row["unit"] == "" and row["uncertain"]
    assert "1234567" not in str(result)
    low = read_table([Cell("测试项目 15 U/L", 2, 4, 89, 12, score=0.74)], 100, 30)
    assert low["rows"][0]["uncertain"]


@pytest.mark.parametrize("data,status", [
    (b"", 422), (b"%PDF-1.4\nbad", 422), (b"not-an-image", 415), (b"<svg/>", 415),
])
def test_api_refuses_invalid_or_empty_files_without_echo(data, status):
    with _client() as client:
        response = client.post(_URL, content=data, headers=_HEADERS)
    assert response.status_code == status
    assert "no-store" in response.headers["cache-control"]
    assert "not-an-image" not in response.text
    assert "Traceback" not in response.text


def test_loopback_only_origins_and_limits_are_enforced():
    with _client() as client:
        for origin in ("https://public.example", "http://127.0.0.1:8089", "https://127.0.0.1:8088", "null"):
            res = client.post(_URL, content=b"x", headers={**_HEADERS, "origin": origin})
            assert res.status_code == 403
        assert client.post(_URL, files={"file": ("report.png", b"x")}).status_code == 415
        assert client.post(_URL + "?rotate=67", content=b"x", headers=_HEADERS).status_code == 422
        res = client.post(_URL, content=iter([b"0" * (1024*1024)] * 17), headers=_HEADERS)
        assert res.status_code == 413
    with _client("192.168.0.2") as client:
        assert client.post(_URL, content=b"x", headers=_HEADERS).status_code == 403


def test_text_pdf_native_extraction_is_page_scoped_and_no_ocr(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(extractor, "_recognize", lambda _: pytest.fail("可用文字层不应启动 OCR"))
    with _client() as client:
        data = text_pdf()
        page1 = client.post(_URL, content=data, headers=_HEADERS)
        page2 = client.post(_URL + "?page=2", content=data, headers=_HEADERS).json()
        assert client.post(_URL + "?page=3", content=data, headers=_HEADERS).status_code == 422
    assert page1.status_code == 200
    assert "no-store" in page1.headers["cache-control"]
    assert not list(tmp_path.iterdir())
    result = page1.json()
    assert result["pages"] == 2 and result["method"] == page2["method"] == "pdf-text"
    assert result["date"] == DATE and page2["date"] == "2026-12-18"
    assert [tuple(r[k] for k in ("name", "value", "unit", "reference")) for r in result["rows"]] == ROWS
    assert [r["name"] for r in page2["rows"]] == ["肌酐", "丙氨酸氨基转移酶"]
    assert "SAMPLE123456789" not in str(result)
    preview = base64.b64decode(result["preview"].split(",")[1])
    with Image.open(BytesIO(preview)) as img:
        assert img.format == "JPEG" and not img.getexif()


def _encode(image: Image.Image, fmt="JPEG", **kwargs) -> bytes:
    buf = BytesIO()
    image.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def test_broken_ocr_can_still_preview_and_manually_transcribe(monkeypatch):
    def unavailable(_):
        raise RuntimeError("PRIVATE_INPUT")

    monkeypatch.setattr(extractor, "_recognize", unavailable)
    exif = Image.Exif()
    exif[315] = "PRIVATE_AUTHOR"
    image = _encode(Image.new("RGB", (410, 180), "white"), exif=exif)
    result = extractor.extract_report_page(image, rotate=90)
    assert not result["rows"] and result["method"] == "manual"
    assert "PRIVATE_INPUT" not in str(result)
    preview = base64.b64decode(result["preview"].split(",")[1])
    with Image.open(BytesIO(preview)) as img:
        assert img.size == (180, 410) and not img.getexif()


@pytest.mark.skipif(not Path("C:/Windows/Fonts/msyh.ttc").is_file(), reason="合成中文样本需要本机微软雅黑")
def test_real_chinese_photo_scanned_pdf_and_blur_use_only_local_files(monkeypatch, tmp_path):
    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise OSError("offline")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    extractor._ocr_engine.cache_clear()
    image = photograph("msyh.ttc")
    photo = extractor.extract_report_page(_encode(image, quality=76))
    scan = extractor.extract_report_page(scanned_pdf([screenshot()]))
    blurred = extractor.extract_report_page(_encode(image.filter(ImageFilter.GaussianBlur(8)), quality=66))
    assert not attempts and not list(tmp_path.iterdir())
    assert not blurred["rows"] and blurred["warnings"] and blurred["method"] == "ocr"
    for result in (photo, scan):
        assert result["method"] == "ocr" and result["date"] == DATE
        fields = [(r["name"], r["value"], r["unit"], r["reference"]) for r in result["rows"]]
        assert fields[:4] == ROWS[:4]
        assert len(fields) == 5
        assert fields[4][0:2] == ROWS[4][0:2] and fields[4][-1] == ROWS[4][-1]
        assert fields[4][2] == "g/L" or (not fields[4][2] and result["rows"][4]["uncertain"])
