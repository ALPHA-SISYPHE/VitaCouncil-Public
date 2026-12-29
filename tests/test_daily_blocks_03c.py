"""同一事项在两个日期重复发生，固定时段和完整本人引文都要通过核验。"""
from copy import deepcopy
from datetime import date

import pytest

from core.group_reply import ReplyTarget
from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _validated, verify_entry_provenance
from tests.test_coordinator import Remote, _fact, _scope, _receipt, _trace, FOOD, MOVE, RISK, offline
from tests.test_schedule_blocks_03c import _rows
from tests.test_team_continuity import _command
from tests.test_v2_meal_period import command, rotation


TODAY = date(2026, 12, 28)
DAYS = ["2027-01-05", "2027-01-06"]
START = "下周二和周三去展馆工作，给我排两天的三餐和散步。"
BUSY = "每天上午八点到十点、下午一点到四点都在巡场"
REST = "。吃饭都在家做。白天想走二十分钟。"
RAW = START + BUSY + REST
AGAIN = "2027年1月5日周二和1月6日周三，两天都是08:00到10:00巡场、13:00到16:00巡场，记得避开。"
REQUEST = "现在请把两天三餐和散步一起排好，列出来。"


def blocks():
    return _rows(("Tue", "Wed"), "巡场", (("08:00", "10:00"), ("13:00", "16:00")))


def validate(raw, quote, data):
    return _validated("fixed_schedule", data, quote, raw, block_anchor=TODAY)


@pytest.mark.parametrize("text", [START + BUSY, AGAIN, AGAIN.replace("日周", "号周"),
                                  START + BUSY.replace("上午八点到十点", "08:00-10:00")])
def test_bound_statement_does_not_create_weekly_repeats(text):
    source = text + REST
    for data in (blocks(), [dict(v, date=DAYS[i//2]) for i, v in enumerate(blocks())]):
        assert [s["date"] for s in validate(source, text, data)] == [DAYS[0]]*2 + [DAYS[1]]*2


@pytest.mark.parametrize("txt", [START + BUSY, AGAIN])
@pytest.mark.parametrize("which", ["incomplete", "duplicate", "other_date", "wrong_day", "time", "label", "not_fixed"])
def test_one_missing_or_invented_slot_rejects_all(txt, which):
    data = blocks()
    if which == "incomplete":
        data.pop()
    elif which == "duplicate":
        data[-1] = data[0]
    else:
        data[-1].update({"other_date": {"date": "2027-01-13"}, "wrong_day": {"day_of_week": "Thu"},
                         "time": {"end_time": "17:00"}, "label": {"label": "签到"},
                         "not_fixed": {"is_fixed": False}}[which])
    with pytest.raises(ValueError):
        validate(txt, txt, data)


@pytest.mark.parametrize("text", [
    "我朋友" + START + BUSY, "同事" + START + BUSY, "如果" + START + BUSY,
    START + BUSY + "。周二不用。", START + BUSY + "。实际取消了。",
    START.replace("周三", "周四") + BUSY, START + BUSY.replace("巡场", "空闲"),
    AGAIN.replace("周三", "周六"), AGAIN.replace("6日", "7日"),
    AGAIN.replace("10:00巡场", "10:00开会"), AGAIN.replace("巡场，", "交班，"),
    AGAIN.replace("两天都是", "两天分别"), AGAIN.replace("13:00", "09:00"),
])
def test_no_mixed_or_retracted_authority(text):
    with pytest.raises(ValueError):
        validate(text, text, blocks())


def test_truncated_quotation_cannot_borrow_the_period():
    with pytest.raises(ValueError):
        validate(RAW, BUSY, blocks())


def tasks(client, raw):
    args = command(authorization_quote=raw, rotation=[rotation(s, scene="home")
                   for s in ("breakfast", "lunch", "dinner")])
    client.roles[FOOD] = [dict(tool="calculate_meal_or_plan", arguments=args), "三餐已分别核对。"]
    client.roles[MOVE] = [_command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                        sessions=[dict(date=day, start_time="10:20", duration_min=20, exercise="散步")
                                  for day in DAYS], constraints=dict(scene="outdoor", equipment="none",
                                                                    intensity="low")), "巡场之间可以走二十分钟。"]
    client.roles[RISK] = ["只核对是否有其它限制。"]
    client.replies = [_receipt("可以查看三餐和巡场空档中的散步。", 6, 2)] * 2


def setup(incomplete=False):
    client = Remote()
    service = client.service()
    service._clock = lambda: TODAY
    client.facts = [_scope(RAW, FOOD, MOVE, ask_only=False, coupled=True),
                    _fact("plan_window", "weekday", START), _fact("plan_duration", 2, START),
                    _fact("fixed_schedule", blocks()[:-1] if incomplete else blocks(), START + BUSY)]
    tasks(client, RAW)
    trace = client.begin(service, RAW)
    return client, service, trace


def delivery(trace):
    assert [s.date for s in trace.profile.fixed_schedule] == [DAYS[0]]*2 + [DAYS[1]]*2
    assert list(trace.final_plan.meal_plan.daily_plans) == DAYS
    assert all(len(d.meals) == 3 for d in trace.final_plan.meal_plan.daily_plans.values())
    assert [(s.date,s.start_time,s.end_time) for s in trace.final_plan.exercise_and_schedule.exercise_sessions] == [
        (dt,"10:20","10:40") for dt in DAYS]


def test_accepted_first_pass_is_archived_with_precise_days():
    client, service, trace = setup()
    assert client.order.count("entry") == 1
    delivery(trace)
    state = decode_turn(encode_turn(service.store.get(trace.session_id)))
    assert "fixed_schedule" in verify_entry_provenance(state.profile)["accepted_paths"]
    item = next(k for k in state.profile.entry_provenance["fields"] if k["path"] == "fixed_schedule")
    assert item["block_anchor"] == TODAY.isoformat()
    item["block_anchor"] = "2027-01-04"
    assert "fixed_schedule" not in verify_entry_provenance(state.profile)["accepted_paths"]


@pytest.mark.parametrize("change", ["confirmed", "with_question", "question", "low", "no_plan", "changed"])
def test_only_new_binding_with_own_request_can_continue_after_draft(change):
    client, service, parent = setup(True)
    assert not parent.final_plan.meal_plan and not parent.final_plan.exercise_and_schedule
    state = service.store.get(parent.session_id)
    assert state.entry_profile.get("schedule_review_pending")
    original = encode_turn(state)
    coach = next(row for row in parent.artifacts if row.expert_id == MOVE)
    ref = ReplyTarget(session_id=parent.session_id, kind="expert",
                      artifact_id=coach.artifact_id, version=coach.artifact_version)
    text = AGAIN + ("先不要排表，只问一下散步舒服吗？" if change=="no_plan" else REQUEST)
    if change == "with_question":
        text += "也请说说为什么选这个时段？"
    if change == "changed":
        text = text.replace("5日","12日").replace("6日","13日")
    client.facts = [_scope(text, FOOD, MOVE, ask_only=change=="question", coupled=True),
                    _fact("fixed_schedule", deepcopy(blocks()), text.split("。")[0])]
    if change == "low":
        client.facts[1]["confidence"] = .4
    tasks(client, text)
    child = _trace(service,service.follow_up_chat(parent.session_id,text,reply_to=ref))
    current = service.store.get(child.session_id)
    assert encode_turn(service.store.get(parent.session_id)) == original
    if change in {"confirmed", "with_question"}:
        assert current.entry_profile.get("confirmed_schedule_request")
        delivery(child)
    else:
        assert not current.entry_profile.get("confirmed_schedule_request")
        assert not child.final_plan.meal_plan and not child.final_plan.exercise_and_schedule
