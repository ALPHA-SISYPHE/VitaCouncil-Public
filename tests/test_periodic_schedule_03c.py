"""重复占用必须由模型明确提案，时钟、重复规则、归属与日期独立复核。"""
from copy import deepcopy
from datetime import date

import pytest

from agents.live_fitness import _day_windows
from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _available_window, _clarifies_window, _repair_schedule, _validated, verify_entry_provenance
from core.schemas import BlackboardContext
from tests.test_profile_extraction import proposal
from tests.test_v31_relative_schedule import read
from tools.meal_revision import fixed_windows


TODAY = date(2028, 2, 28)
DAY = "2028-02-29"
BOUND = "明日上午八点至十点在实验室"
RULE = "逢整点和半点开始都要记录水位前五分钟"
SOURCE = "@值班助手 我在楼上办公，" + BOUND + "，" + RULE
RAW = SOURCE + "。帮我找时间做两次安静的活动，不能离岗。"
ROW = dict(start_time="08:00", end_time="10:00", label="记录水位", is_fixed=True,
           repeat=dict(every_minutes=30, busy_minutes=5))
PAIRS = [("08:00", "08:05"), ("08:30", "08:35"), ("09:00", "09:05"), ("09:30", "09:35")]
ROWS = [dict(start_time=a, end_time=b, label="记录水位", is_fixed=True) for a, b in PAIRS]


def _role(raw=RAW, **options):
    data = dict(roles=["fitness_schedule"], primary="fitness_schedule", coupled=False, ask_only=False,
                safety="screened")
    return proposal("team_scope", data | options, raw)


def _constraint():
    return proposal("constraints", [BOUND, "不能离岗"], RAW[RAW.index(BOUND):])


@pytest.mark.parametrize("quote", [SOURCE, SOURCE.split(" ", 1)[1], RAW])
@pytest.mark.parametrize("rows", [[ROW], ROWS])
def test_both_explicit_proposals_replay_with_the_same_dates_and_conflicts(quote, rows):
    state, client = read(RAW, [_role(), _constraint(), proposal("fixed_schedule", rows, quote)], today=TODAY)
    assert len(client.calls) == 1 and not state.entry_profile.get("schedule_review_pending")
    assert "every_minutes" in client.calls[0][0]["content"]
    profile = decode_turn(encode_turn(state)).profile
    assert profile.constraints == [BOUND, "不能离岗"]
    assert [(s.start_time, s.end_time) for s in profile.fixed_schedule] == PAIRS
    assert all(s.date == DAY and s.day_of_week == "Tue" and s.label == "记录水位" and s.is_fixed
               for s in profile.fixed_schedule)
    assert fixed_windows(profile, "2028-03-07") == [None] * 4
    proof = verify_entry_provenance(profile)
    assert proof["paths"]["fixed_schedule"]["calendar_anchor"] == TODAY.isoformat()
    assert proof["paths"]["fixed_schedule"]["quote"] == quote
    report = _day_windows(profile, BlackboardContext(), [DAY], DAY, 5,
                          [dict(start_time="08:00", end_time="10:00", precision="minute")])
    assert [(w["start_time"], w["end_time"]) for w in report["available_windows"]] == [
        ("08:05", "08:30"), ("08:35", "09:00"), ("09:05", "09:30"), ("09:35", "10:00")]


@pytest.mark.parametrize("text,interval,busy,count", [
    ("我明天上午八点至十点在实验室，每半小时的前五分钟要记录水位", 30, 5, 4),
    ("后天我从 08:00 到 10:00，每小时的前七分钟必须记录水位", 60, 7, 2),
    ("明天 08:00–10:00，我每三十分钟的前五分钟要记录水位", 30, 5, 4),
    ("本人今天 08:00–10:00，每15分钟的前3分钟均须记录水位", 15, 3, 8),
    ("我明天 08:00–10:00，每逢整点开始要记录水位前十分钟", 60, 10, 2),
    ("明天 08:00–10:00，每半小时的前五分钟我得记录水位", 30, 5, 4),
])
def test_variable_intervals_are_bound_to_the_exact_words(text, interval, busy, count):
    item = dict(ROW, repeat=dict(every_minutes=interval, busy_minutes=busy))
    entries = _validated("fixed_schedule", [item], text, text, schedule_today=TODAY)
    assert len(entries) == count and entries[0]["end_time"] == f"08:{busy:02d}"
    assert entries[-1]["end_time"] < "10:00"


@pytest.mark.parametrize("text", [
    BOUND + "，" + RULE, "我同事" + BOUND + "，" + RULE, "据说" + SOURCE, "例如" + SOURCE,
    "如果" + SOURCE, SOURCE + "？", SOURCE + "。我后来取消了。", SOURCE + "，最后一次除外",
    SOURCE.replace("明日", "明日或后天"), SOURCE.replace("十点", "七点"),
    SOURCE.replace("八点", "八点十分"), SOURCE.replace("十点", "十点零五"),
    SOURCE.replace("开始都要", "都要"), SOURCE.replace("开始都要", "开始不用"),
    SOURCE.replace("开始都要", "开始可能要"), SOURCE.replace("记录水位", "休息"),
    SOURCE.replace("记录水位", "做操"), SOURCE.replace("记录水位", "活动"),
    SOURCE.replace("记录水位", "帮同事记录水位"), SOURCE.replace("前五分钟", "前半段"),
    SOURCE.replace("前五分钟", "前五分钟左右"), SOURCE.replace("前五分钟", "后五分钟"),
    SOURCE.replace("前五分钟", "前三十分钟"), SOURCE.replace("整点和半点", "整点或半点"),
    SOURCE.replace("整点和半点", "整点，另外半点"), SOURCE.replace("都要", "小陈要"),
])
def test_uncertain_or_nonpersonal_recurring_duty_cannot_be_confirmed(text):
    row = dict(ROW, label=next((term for term in ("休息", "做操", "活动") if term in text), ROW["label"]))
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [row], text, text, schedule_today=TODAY)


@pytest.mark.parametrize("changes", [
    dict(is_fixed=False), dict(label="实验室"), dict(label="水位"), dict(label="监测水位"),
    dict(date="2028-02-28"), dict(end_day_of_week="Wed"), dict(day_of_week="Fri"),
    dict(start_time="08:30"), dict(end_time="10:30"), dict(subject="self"),
    dict(repeat=None), dict(repeat=dict(every_minutes=30, busy_minutes=8)),
    dict(repeat=dict(every_minutes=60, busy_minutes=5)),
    dict(repeat=dict(every_minutes=30, busy_minutes=5, authorized=True)),
    dict(repeat=dict(every_minutes=30.0, busy_minutes=5)),
])
def test_source_does_not_authorize_invented_fields_or_a_different_rule(changes):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [dict(ROW, **changes)], SOURCE, RAW, schedule_today=TODAY)


@pytest.mark.parametrize("rows", [
    ROWS[:1], ROWS[1:], [*ROWS, ROWS[-1]], ROWS[::-1], [dict(ROWS[0], end_time="08:06"), *ROWS[1:]],
    [*ROWS[:-1], dict(ROWS[-1], date="2028-03-01")], [*ROWS[:-1], dict(ROWS[-1], is_fixed=False)],
    [*ROWS[:-1], dict(ROWS[-1], label="实验室")], [dict(ROWS[0], end_time="10:00")],
])
def test_expanded_form_is_all_or_nothing(rows):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", rows, SOURCE, RAW, schedule_today=TODAY)


@pytest.mark.parametrize("quote", [BOUND, BOUND + "，" + RULE, SOURCE[:-1], RULE])
def test_truncated_quote_cannot_hide_subject_or_recurrence(quote):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [ROW], quote, RAW, schedule_today=TODAY)


@pytest.mark.parametrize("wrong", [None, [dict(ROWS[0], end_time="10:00")]])
def test_single_bounded_repair_needs_new_model_proposal_and_keeps_other_conditions(wrong):
    initial = [_role(), _constraint()]
    if wrong:
        initial.append(proposal("fixed_schedule", wrong, SOURCE))
    correction = [proposal("fixed_schedule", [ROW], SOURCE), proposal("goals", ["不能离岗"], RAW)]
    state, client = read(RAW, initial, correction, today=TODAY)
    assert len(client.calls) == 2 and "every_minutes" in client.calls[-1][0]["content"]
    assert len(state.profile.fixed_schedule) == len(PAIRS)
    assert not state.entry_profile.get("schedule_review_pending")
    assert state.profile.constraints == [BOUND, "不能离岗"] and not state.profile.goals


@pytest.mark.parametrize("correction", [[], TimeoutError(), [proposal("fixed_schedule", [ROW], SOURCE, .5)],
                                        [proposal("available_window", ["08:00", "10:00"], RAW)]])
def test_failed_repair_does_not_grant_a_default_window(correction):
    state, client = read(RAW, [_role(), _constraint()], correction, today=TODAY)
    assert len(client.calls) == 2 and state.entry_profile.get("schedule_review_pending")
    assert not state.profile.fixed_schedule
    obj = dict(facts=[proposal("available_window", ["08:00", "10:00"], RAW)])
    assert not _available_window(obj, RAW) and not _clarifies_window(obj, RAW, RAW)


@pytest.mark.parametrize("uncertain", [proposal("available_window", ["08:00", "10:00"], RAW),
                                       proposal("fixed_schedule", [ROW], SOURCE, .4)])
def test_an_outer_window_or_low_score_is_not_an_authority_to_proceed(uncertain):
    state, client = read(RAW, [_role(), uncertain], today=TODAY)
    assert len(client.calls) == 1 and not state.profile.fixed_schedule
    assert state.entry_profile.get("schedule_review_pending")


def test_existing_constraints_can_only_trigger_one_review_of_a_window_misclassification():
    window = proposal("available_window", ["08:00", "10:00"], RAW)
    state, client = read(RAW, [_role(), _constraint(), window],
                         [proposal("fixed_schedule", [ROW], SOURCE)], today=TODAY)
    assert len(client.calls) == 2 and len(state.profile.fixed_schedule) == 4
    assert not state.entry_profile.get("schedule_review_pending")
    assert "available_window" not in state.profile.model_dump()


def test_another_valid_event_does_not_clear_a_rejected_repeating_rule():
    extra = "后天 14:00–15:00 有例会"
    raw = RAW + extra
    wrong = proposal("fixed_schedule", [dict(ROWS[0], end_time="10:00")], SOURCE)
    other = dict(start_time="14:00", end_time="15:00", label="例会", is_fixed=True)
    state, client = read(raw, [_role(raw), wrong], [proposal("fixed_schedule", [other], extra)], today=TODAY)
    assert len(client.calls) == 2 and state.entry_profile.get("schedule_review_pending")
    assert not state.profile.fixed_schedule


@pytest.mark.parametrize("facts", [[_role()], [_constraint()], [_role(ask_only=True), _constraint()],
                                   [_role(safety="required"), _constraint()]])
def test_text_alone_cannot_write_a_schedule_or_trigger_a_retry(facts):
    data = {"facts": deepcopy(facts)}
    assert not _repair_schedule(data, RAW, None, "offline", schedule_today=TODAY, joint=True)
    assert data["facts"] == facts


def test_reloaded_evidence_cannot_shorten_a_busy_segment():
    state, _ = read(RAW, [_role(), proposal("fixed_schedule", [ROW], SOURCE)], today=TODAY)
    current = deepcopy(state.profile)
    row, = current.entry_provenance["fields"]
    evidence = current.entry_evidence[row["evidence_id"]]
    current.fixed_schedule[0].end_time = "08:04"
    row["value"][0]["end_time"] = evidence["value"][0]["end_time"] = "08:04"
    assert "fixed_schedule" not in verify_entry_provenance(current)["accepted_paths"]
