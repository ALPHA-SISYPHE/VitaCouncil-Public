"""同一分句组里可以独立描述睡眠和固定占用，睡眠不参与多段占用的笛卡尔积。"""
import pytest

from core.profile_extract import _validated
from tests.test_schedule_blocks_03c import _rows, _SOURCE


@pytest.mark.parametrize("when", ["平时 23:30 睡 07:30 起", "每天22:30睡、第二天6:30起",
                                    "我一般晚上十一点入睡次日早上六点起床"])
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("multi", [True, False])
def test_sleep_clause_does_not_make_another_occupation(when, first, multi):
    duty = _SOURCE if multi else "周一和周四08:05到10:00要监考"
    expected = _rows() if multi else _rows(pairs=(("08:05", "10:00"),))
    raw = ("，".join([when, duty]) if first else "，".join([duty, when])) + "。"
    checked = _validated("fixed_schedule", expected, duty, raw)
    assert checked == [dict(row, end_day_of_week=None) for row in expected]
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _rows(pairs=(("22:30", "06:30"),)), duty, raw)
    if multi:
        with pytest.raises(ValueError):
            _validated("fixed_schedule", expected[:2], duty, raw)


@pytest.mark.parametrize("suffix", ["晚上22:30睡到6:30起还要监考", "22:30睡、第二天6:30起，刚才的监考取消",
                                    "睡觉前22:30到23:00还要开会，第二天6:30起", "我22:30到23:00要值守"])
def test_do_not_strip_qualifiers_or_additional_duties(suffix):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _rows(), _SOURCE, _SOURCE + "，" + suffix)
