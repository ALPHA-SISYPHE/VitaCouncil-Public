from datetime import date

import pytest

from core.profile_extract import _calendar_start, _period_length


@pytest.mark.parametrize("written", [
    "2028年2月29号", "2028年 02月 29日", "2028/2/29", "2028-2-29", "2028-02-29",
])
def test_literal_date_and_iso_value_agree(written):
    quote = written + "开始"
    for form in (written, "2028-02-29"):
        assert _calendar_start(form, quote, "想从" + quote, date(2028, 1, 1)) == "2028-02-29"
    quoted = written + "到2028年03月2日"
    assert _period_length({"through": "2028-03-02"}, "2028-02-29", quoted, quoted) == 3


@pytest.mark.parametrize("value,quote,raw", [
    ("2027-02-29", "2027年2月29日", "2027年2月29日"),
    ("2028-02-29", "2月29日", "2028年2月29日"),
    ("2028-02-29", "2028年2月28日", "从2028年2月28日到2028年2月29日"),
    ("2028-02-29", "2028年2月29日", "2028年2月29日；2028年2月29日"),
    ("2028-02-29", "2028-02-29", "12028-02-29"),
    ("2028-02-02", "2028-02-2", "2028-02-29"),
    ("2028-02-02", "2028/02-02", "2028/02-02"),
    ("2028-02-02", "2028年2月2", "2028年2月20日"),
    ("2028-02-29", "从三月起", "2028-02-29看牙，从三月起"),
])
def test_calendar_rejects_impossible_unbound_ambiguous_or_partial_dates(value, quote, raw):
    with pytest.raises(ValueError):
        _calendar_start(value, quote, raw, date(2026, 12, 28))
    with pytest.raises(ValueError):
        _period_length({"through": value}, "2028-02-01", quote, raw)


def test_clock_immediately_after_chinese_calendar_date_does_not_change_day():
    quote = "2028年2月29日"
    assert _calendar_start("2028-02-29", quote, quote + "7点出门", date(2027, 1, 1)) == "2028-02-29"
