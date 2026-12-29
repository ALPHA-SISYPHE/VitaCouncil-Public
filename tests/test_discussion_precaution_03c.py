"""公开的健康答疑不能授予计划许可。真实待办与停练信号仍须传递。"""
import pytest

from core.group_reply import resolve_reply
from core.group_thread import safe_pointer
from tests.test_group_discussion_03c import (RISK, FOOD, case, run, post, _command, _scope,
                                             _receipt, offline, _trace)
from tests.test_coordinator import _fact


def advice(*, check=True, holding=False, consult=True):
    c = case(RISK, text="刚扭了一下，今天搬货让同事来，我只坐着收款行吗？")
    c.facts = [_scope(c.text, RISK, ask_only=consult, safety="required", delivery="team")]
    c.roles[RISK] = ([_command("check_red_flags")] if check else []) + [
        post("坐着收款时让同事负责搬货。现在无法判断伤势，需要时请及时就医。", hold_activity=holding)]
    c.replies = [_receipt("今天把搬货交给同事，收款时也注意别用受伤的手。")]
    return c, run(c)


def test_explained_precaution_does_not_invent_an_unavailable_lab_or_a_clearance():
    c, s = advice(holding=True)
    assert not s.final_plan.uncertainty_clinic_list
    assert not s.final_plan.meal_plan and not s.final_plan.exercise_and_schedule
    assert s.entry_profile["hold_activity"] and s.final_plan.reply_source == "team_model"
    ref = resolve_reply(c.srv.store, s, {"session_id": s.session_id, "kind": "summary"})
    assert safe_pointer(s, ref)["excerpt"] == s.final_plan.summary_markdown
    s.entry_profile["stopped_reference"] = True
    assert "excerpt" not in safe_pointer(s, ref)


@pytest.mark.parametrize("check,consult", [(False, True), (True, False)])
def test_unchecked_health_or_a_plan_still_requires_verified_facts(check, consult):
    _, s = advice(check=check, consult=consult)
    assert s.final_plan.uncertainty_clinic_list and not s.final_plan.exercise_and_schedule


def test_a_failed_or_stale_check_cannot_suppress_a_precaution():
    from core.discussion import answered_precaution
    _, s = advice()
    row, = s.artifacts
    assert answered_precaution(s, row)
    s.entry_profile["pending_labs"] = True
    assert not answered_precaution(s, row)
    del s.entry_profile["pending_labs"]
    row.structured_artifact.assessment_metadata["tool_trace"][0]["result"]["alerts"].append("recheck")
    assert not answered_precaution(s, row)


def test_taste_in_the_latest_question_is_not_a_second_request_to_replan():
    c = case(FOOD, text="早点太干怎么搭？")
    c.roles[FOOD] = [post("配一杯无糖豆浆。")]
    parent = run(c)
    text = "我不喜欢豆浆，换成什么顺口？"
    c.facts = [_scope(text, FOOD, ask_only=True, delivery="expert"),
               _fact("dietary_preferences", ["我不喜欢豆浆"], "我不喜欢豆浆")]
    answer = "那就配碗小米粥，趁温热慢慢吃。"
    c.roles[FOOD] = [post(answer)]
    child = _trace(c.srv, c.srv.follow_up_chat(parent.session_id, text))
    assert child.condition_changes and child.final_plan.reply_source == "expert"
    assert child.final_plan.summary_markdown == answer and not child.final_plan.meal_plan
