"""周期占用不完整时，仅核对已提交的活动，不能补录或捏造用户日程。"""
from datetime import date
import json

import pytest

from core.model_client import ChatCompletion, ModelCallManager
from core.profile_extract import _periodic_request, _validated, periodic_activity_clearance, verify_entry_provenance
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_profile_extraction import proposal
from tests.test_v31_relative_schedule import read


TODAY = date(2028, 2, 28)
DATE = "2028-02-29"
DUTY = "周二下午两点到五点我在中控室值守，每小时开头12分钟和最后9分钟必须核对读数"
LIMITS = "其他时候只能坐在原地，手得能马上继续工作"
GOAL = "帮我安排两次，每次8分钟的坐姿活动，给我时间和动作说明"
RAW = DUTY + "，" + LIMITS + "。" + GOAL + "。"
ROLE = dict(roles=["fitness_schedule"], primary="fitness_schedule", coupled=False,
            safety="screened", ask_only=False)
ROW = dict(start_time="14:00", end_time="17:00", label="核对读数", is_fixed=True, day_of_week="Tue")
FULL = dict(ROW, repeat=dict(every_minutes=60, busy_minutes=12, last_minutes=9))
BUSY = [["14:00", "14:12"], ["14:51", "15:00"], ["15:00", "15:12"],
        ["15:51", "16:00"], ["16:00", "16:12"], ["16:51", "17:00"]]
FREE = [["14:12", "14:51"], ["15:12", "15:51"], ["16:12", "16:51"]]
ACTIVITY = [["14:25", "14:33"], ["16:20", "16:28"]]
REPLY = "周二（2月29日）14:25–14:33、16:20–16:28。坐稳，双脚交替轻抬，双手留在工作位置，随时能停。"


def _facts(row, raw=RAW):
    return [proposal("team_scope", ROLE, raw), proposal("plan_window", "weekday", raw),
            proposal("goals", [GOAL], GOAL), proposal("constraints", LIMITS.split("，"), LIMITS),
            proposal("fixed_schedule", [row], DUTY)]


@pytest.mark.parametrize("phase", ["开头", "开头的", "最开始的", "头", "起始的", "最初", "最前", "前"])
@pytest.mark.parametrize("cycle", ["每小时", "每个钟头的"])
@pytest.mark.parametrize("period", ["12分钟和最后9分钟", "十二分钟与末尾的九分钟", " 12 分钟 和 最后 9 分钟"])
def test_periodic_heads_and_tails_remain_bound_to_the_named_day(phase, cycle, period):
    raw = RAW.replace("每小时开头12分钟和最后9分钟", cycle + phase + period)
    source, actual, count, duration = _periodic_request(raw, TODAY)
    assert (actual.isoformat(), count, duration) == (DATE, 2, 8)
    assert source.action == "核对读数"
    quote = raw.split("，其他")[0]
    rows = _validated("fixed_schedule", [FULL], quote, raw, schedule_today=TODAY)
    assert [[r["start_time"], r["end_time"]] for r in rows] == BUSY
    assert all((r["day_of_week"], r["date"]) == ("Tue", DATE) for r in rows)


@pytest.mark.parametrize("text", [
    "其他时候我只能坐着，双手要随时能打字", "其余时间需要保持坐姿，手不能离开键盘",
    "剩余时段只能坐在工位上，不能占用双手", "剩下的时间坐在原位，双手必须保持空闲",
    "必须坐在座位上，手要能立即继续工作", "别的时候原地坐着，双手需要空着",
])
@pytest.mark.parametrize("sep", ["，", "。"])
def test_only_explicit_workstation_constraints_can_be_separated(text, sep):
    raw = RAW.replace("，" + LIMITS, sep + text)
    source, actual, count, duration = _periodic_request(raw, TODAY)
    assert (actual.isoformat(), count, duration) == (DATE, 2, 8)
    assert source.clause == "每小时开头12分钟和最后9分钟必须核对读数"
    assert not source.contains_free_interval(14 * 60 + 11, 14 * 60 + 15)


@pytest.mark.parametrize("change", [
    ("周二", "每周二"), ("我在", "同事在"), ("我在", "我们在"), ("我在", "如果我在"),
    ("开头12分钟", "开头十几分钟"), ("开头12分钟", "开头十二分钟左右"),
    ("最后9分钟", "后9分钟"), ("最后9分钟", "最后48分钟"), ("最后9分钟", "最后一次"),
    ("必须核对读数", "不用核对读数"), ("必须核对读数", "要么核对读数要么休息"),
    ("其他时候", "其他时候还得盯屏幕，"), ("其他时候", "改为其他时候"),
    ("只能坐在原地", "不能活动"), ("只能坐在原地", "坐着也没空"),
    ("手得能马上继续工作", "手不能停下工作"), ("手得能马上继续工作", "手得能马上继续工作但还要接电话"),
    ("手得能马上继续工作", "手得能马上继续工作，第二小时除外"),
    ("手得能马上继续工作", "双手要随时能打字，15:20到15:40还有会"),
    ("手得能马上继续工作", "手得能马上继续工作，其他时间不得运动"),
    ("手得能马上继续工作", "手得能马上继续工作。其余时间必须搬货"),
    ("，手得能马上继续工作", "。手不能停下工作"),
    ("，手得能马上继续工作", "。手也要不停工作"),
    ("，手得能马上继续工作", "。要接电话"),
    ("，手得能马上继续工作", "\n必须继续录入数据"),
    ("两次，每次8分钟", "两次，每次约8分钟"), ("两次，每次8分钟", "两次，每次8分钟或9分钟"),
])
def test_ambiguous_or_other_duties_cannot_be_removed_by_splitting_the_quote(change):
    with pytest.raises(ValueError):
        _periodic_request(RAW.replace(*change), TODAY)


@pytest.mark.parametrize("wrong", [
    ROW, dict(ROW, end_time="14:12"), dict(ROW, repeat=dict(every_minutes=60, busy_minutes=12)),
    dict(ROW, repeat=dict(every_minutes=60, busy_minutes=12, last_minutes=8)),
])
def test_two_high_confidence_incomplete_proposals_cannot_write_fixed_schedule(wrong):
    rows = _facts(wrong)
    state, client = read(RAW, rows, [rows[-1]], today=TODAY)
    assert len(client.calls) == 2
    assert state.entry_profile.get("schedule_review_pending")
    assert not state.profile.fixed_schedule and state.profile.plan_start_date == DATE
    assert "fixed_schedule" not in verify_entry_provenance(state.profile)["accepted_paths"]


@pytest.mark.parametrize("quote", [DUTY[:-1], DUTY[2:], DUTY.split("和")[0], DUTY.split("，")[1]])
def test_posture_does_not_justify_a_truncated_rule(quote):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [FULL], quote, RAW, schedule_today=TODAY)


def _service(*, bad_window=False, reply=REPLY, wrong=ROW):
    class Transport:
        model = "offline-workstation"
        submitted = False
        reviews = 0

        def complete(self, messages, *, timeout):
            system = messages[0]["content"]
            if "只更正 fixed_schedule" in system:
                self.reviews += 1
                answer = dict(facts=[_facts(wrong)[-1]])
            elif "本次一并完成接待" in system or system.startswith("只读用户原话"):
                answer = dict(facts=_facts(wrong), uncertainties=[])
            elif "对照核对表进行交付" in system:
                answer = dict(reply=reply, meals=0, activities=2, pending=[])
            elif not self.submitted:
                self.submitted = True
                windows = [dict(date=DATE, start_time=a, end_time=b, precision="minute") for a, b in FREE]
                if bad_window:
                    windows[1]["start_time"] = "15:11"
                answer = dict(tool="commit_fitness_plan", arguments=dict(
                    scope="partial_week", knee_injury=False,
                    sessions=[dict(date=DATE, start_time=a, duration_min=8, exercise="坐姿踏步") for a, _ in ACTIVITY],
                    constraints=dict(scene="home", equipment="none", intensity="low"),
                    availability_windows=windows))
            else:
                answer = reply
            return ChatCompletion(answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False), 11, 7)

    client = Transport()
    service = EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                            runner=InlineRunner(), clock=lambda: TODAY, clarification_timeout=None, coordinator=True)
    session = service.start_chat(UserHealthProfile(raw_text=RAW))
    state = service.store.get(session.session_id)
    assert client.reviews == 1 and client.submitted and state.judgments[0].status == "ADOPTED"
    assert not state.profile.fixed_schedule
    return state


@pytest.mark.parametrize("wrong", [ROW, dict(ROW, end_time="14:12")])
@pytest.mark.parametrize("hands", ["双手留在工作位置", "手放在键盘上", "不用手", "双手保持空闲"])
def test_only_the_verified_activities_publish_and_the_partial_proposal_is_not_saved(wrong, hands):
    state = _service(wrong=wrong, reply=REPLY.replace("双手留在工作位置", hands))
    proof = state.entry_profile["periodic_activity_clearance"]
    assert proof["occupied"] == BUSY and proof["windows"] == FREE and proof["activities"] == ACTIVITY
    assert not state.entry_profile.get("schedule_review_pending")
    assert state.profile.entry_provenance["schedule_review_pending"]  # 原始核查记录仍保留
    plan = state.final_plan.exercise_and_schedule
    assert [[s.start_time, s.end_time] for s in plan.exercise_sessions] == ACTIVITY


@pytest.mark.parametrize("options", [
    dict(bad_window=True), dict(reply=REPLY.replace("14:33", "14:34")),
    dict(reply=REPLY.replace("双手留在工作位置", "双手握住哑铃")),
    dict(reply=REPLY.replace("双手留在工作位置", "双手放在脑后")),
    dict(reply=REPLY.replace("坐稳", "起身站立")), dict(reply=REPLY.replace("周二", "周三")),
    dict(reply=REPLY + "每次9分钟。"), dict(reply=REPLY + "总共三次。"), dict(reply=REPLY + "再做一组。"),
    dict(reply=REPLY + "双臂向两侧展开。"),
])
def test_scope_of_schedule_clearance_excludes_unverified_windows_and_contradictory_instructions(options):
    state = _service(**options)
    assert state.entry_profile.get("schedule_review_pending")
    assert "periodic_activity_clearance" not in state.entry_profile
    assert state.final_plan.exercise_and_schedule is None
    assert periodic_activity_clearance(state, state.artifacts[0]) is None
