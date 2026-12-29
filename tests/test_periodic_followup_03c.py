"""只替换模型传输，使用内存中的三轮引擎、回复定位、排程工具和正式发布审计。"""
from copy import deepcopy
from datetime import date
import json

import pytest

from core.group_reply import ReplyTarget
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_periodic_confirmation_03c import (
    ACTIVITIES, DATE, DUTY, FREE, GOAL, LIMIT, RAW, REPLY, REQUEST, ROLE, ROW, TODAY,
)
from tests.test_profile_extraction import proposal


BOOK = "那帮我把刚才确认的两次七分钟放进3月1日的日程吧。我照着做。"
ADVICE = "两段都可以原地站着轻柔拉伸，肩膀放松。"


def _target(state):
    result = next(row for row in state.artifacts if row.expert_id == "fitness_schedule")
    return ReplyTarget(session_id=state.session_id, kind="expert",
                       artifact_id=result.artifact_id, version=result.artifact_version)


class Transport:
    model = "offline-periodic-followup"

    def __init__(self, *, published=False):
        self.published = published
        self.turn = 0
        self.submitted = set()
        self.assignment = None
        self.book = BOOK
        self.advice = ADVICE
        self.window = [*ACTIVITIES]
        self.third_role = deepcopy(ROLE)
        self.third_reply = REPLY
        self.third_quote = None

    def complete(self, messages, *, timeout):
        system = messages[0]["content"]
        if "只更正 fixed_schedule" in system:
            answer = dict(facts=[])
        elif "本次一并完成接待" in system or system.startswith("只读用户原话"):
            if self.turn == 0:
                facts = [proposal("team_scope", ROLE, RAW), proposal("goals", [GOAL], GOAL),
                         proposal("constraints", [LIMIT], LIMIT), proposal("plan_window", "weekday", DUTY),
                         proposal("fixed_schedule", [ROW], DUTY)]
            elif self.turn == 1:
                facts = [proposal("team_scope", ROLE | dict(ask_only=True), REQUEST),
                         proposal("available_window", ACTIVITIES, REQUEST)]
            else:
                facts = [proposal("team_scope", self.third_role, self.third_quote or self.book),
                         proposal("plan_window", "month_day", self.book.split("分钟")[-1].split("。")[0])]
            answer = dict(facts=facts, uncertainties=[])
        elif "对照核对表进行交付" in system:
            answer = dict(reply=self.advice if self.turn == 1 else self.third_reply,
                          meals=0, activities=0 if self.turn == 1 and not self.published else 2, pending=[])
        else:
            for m in messages:
                text = m["content"]
                if text.startswith("这次是团队协作") and self.turn == 2:
                    self.assignment = json.loads(text.split("\n")[-1])
            if any("validate_health_observations" in m["content"] for m in messages):
                return ChatCompletion("本次没有新的健康问题。", 11, 6)
            if self.turn not in self.submitted and not (self.turn == 1 and not self.published):
                self.submitted.add(self.turn)
                if self.turn in (1, 2) and self.published:
                    answer = dict(tool="review_published_activity", arguments=dict(
                        action="retain", quote=REQUEST if self.turn == 1 else self.book))
                else:
                    windows = [dict(date=DATE, start_time=a, end_time=b, precision="minute") for a, b in FREE]
                    if self.turn == 0 and not self.published:
                        windows[0]["start_time"] = "15:09"
                    answer = dict(tool="commit_fitness_plan", arguments=dict(
                        scope="partial_week", knee_injury=False,
                        sessions=[dict(date=DATE, start_time=a, duration_min=7, exercise="轻柔拉伸")
                                  for a, _ in (ACTIVITIES if not self.turn else self.window)],
                        constraints=dict(scene="home", equipment="none", intensity="low"),
                        availability_windows=windows))
            else:
                answer = [REPLY, self.advice, self.third_reply][self.turn]
        return ChatCompletion(answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False), 12, 6)


def _start(*, published=False):
    transport = Transport(published=published)
    service = EngineService(model_manager=ModelCallManager(transport, extract_profile=True, max_retries=0),
                            runner=InlineRunner(), clock=lambda: TODAY, clarification_timeout=None, coordinator=True)
    first = service.store.get(service.start_chat(UserHealthProfile(raw_text=RAW)).session_id)
    transport.turn = 1
    second = service.store.get(service.follow_up_chat(first.session_id, REQUEST, reply_to=_target(first)).session_id)
    transport.turn = 2
    return transport, service, first, second


def _book(client, service, parent):
    response = service.follow_up_chat(parent.session_id, client.book, reply_to=_target(parent))
    return service.store.get(response.session_id)


def test_user_confirmation_then_new_booking_does_not_inherit_the_coach_draft():
    client, service, first, second = _start()
    assert first.entry_profile["schedule_review_pending"] and not first.final_plan.exercise_and_schedule
    assert second.entry_profile["periodic_windows_confirmed"]["ask_only"]
    assert not second.final_plan.exercise_and_schedule
    before = deepcopy(second.entry_profile)
    third = _book(client, service, second)
    assert not third.entry_profile.get("first_plan") and not third.entry_profile.get("pending_fields")
    assert not third.entry_profile.get("schedule_review_pending") and not third.profile.fixed_schedule
    assert third.entry_profile["periodic_execution"]["activities"] == ACTIVITIES
    assert third.entry_profile["periodic_execution"]["date"] == DATE
    assert client.assignment["confirmed_activity_times"]["intervals"] == ACTIVITIES
    assert [(s.date, s.start_time, s.end_time) for s in third.final_plan.exercise_and_schedule.exercise_sessions] == [
        (DATE, a, b) for a, b in ACTIVITIES]
    assert second.entry_profile == before and not second.profile.fixed_schedule


def test_identical_published_activity_can_only_be_retained():
    client, service, first, second = _start(published=True)
    third = _book(client, service, second)
    assert client.assignment["ask_only"] and "confirmed_activity_times" not in client.assignment
    assert third.final_plan.exercise_and_schedule.exercise_sessions == first.final_plan.exercise_and_schedule.exercise_sessions
    assert "periodic_execution" not in third.entry_profile
    assert next(a for a in third.artifacts if a.expert_id == "fitness_schedule").structured_artifact.planning_audit[
        "turn_outcome"] == "retained"


@pytest.mark.parametrize("error", ["day", "minutes", "count", "ask_only", "quote", "source", "confidence",
                                   "wrong_time", "wrong_posture", "wrong_reply_date", "missing", "clinical"])
def test_source_scope_safety_and_submitted_activity_must_all_agree(error):
    client, service, _, parent = _start()
    if error == "day":
        client.book = BOOK.replace("3月1日", "3月2日")
    elif error == "minutes":
        client.book = BOOK.replace("七分钟", "八分钟")
    elif error == "count":
        client.book = BOOK.replace("两次", "三次")
    elif error == "ask_only":
        client.third_role["ask_only"] = True
    elif error == "quote":
        client.third_quote = "我照着做"
    elif error == "source":
        parent.entry_profile["periodic_window_input"]["value"][0][0] = "16:16"
    elif error == "confidence":
        parent.entry_profile["periodic_window_input"]["confidence"] = .5
    elif error == "wrong_time":
        client.window = [["16:20", "16:27"], ACTIVITIES[1]]
    elif error == "wrong_posture":
        client.third_reply = REPLY.replace("站着", "坐着")
    elif error == "wrong_reply_date":
        client.third_reply = REPLY.replace("周三", "周四")
    elif error == "missing":
        client.window = ACTIVITIES[:1]
    elif error == "clinical":
        parent.entry_profile["requires_safety_review"] = True
    third = _book(client, service, parent)
    assert "periodic_execution" not in third.entry_profile
    assert not third.final_plan.exercise_and_schedule
    assert not third.profile.fixed_schedule
