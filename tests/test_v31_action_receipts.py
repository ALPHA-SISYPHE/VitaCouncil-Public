"""Only eliminate drafting calls whose text is replaced by a verified specialist receipt."""
import json

import pytest

from agents.live_fitness import run_live_fitness
from core.action_review import verify_action
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import install_manager
from core.schemas import BlackboardContext, ExpertId
from tests.test_fitness_followup import _current, _training, _review, continuation, DAYS
from tests.test_live_fitness import call, run_live
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call


def assigned(follow_up=True):
    context = BlackboardContext()
    context.memory_hints["team_assignment"] = {
        "coordinator": "VitaCouncil", "you": "行动教练", "ask_only": False,
        "purpose": "核对一周运动安排", "colleagues": ["营养师"],
    }
    if follow_up:
        context.memory_hints["previous_published_turn"] = {"meals": {}}
    return context


@pytest.mark.parametrize("native", [False, True])
def test_valid_team_activity_receipt_does_not_need_discarded_prose(native, monkeypatch):
    context = assigned()
    p = _current().model_copy(update={"raw_text": "刚才先打招呼。接下来想排一周训练。"})
    if native:
        monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
        tool = native_call("act", "commit_fitness_plan", json.dumps(_training(), ensure_ascii=False))
        manager = NativeSyntheticManager([NativeCompletion(tool_calls=[tool]), NativeCompletion("不会被用的草稿")])
        slot = ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "native_receipt", 1, None)
        with install_manager(manager), artifact_scope(slot):
            result = run_live_fitness(p, context)
        assert verify_action(p, context, result, slot.approved_evidence)
        assert manager.native_calls == 1 and not manager.text_messages
    else:
        result, client, _ = run_live(p, context, call("commit_fitness_plan", _training()), "不会被用的草稿")
        assert len(client.messages) == 1
    assert len(result.structured_artifact.exercise_sessions) == 21
    assert "21" in result.chat_message and "草稿" not in result.chat_message
    assert not any("模型调用失败" in u for u in result.uncertainties)


def test_unchanged_review_requires_a_positive_tool_receipt(continuation):
    p, context = continuation
    context.memory_hints.pop("follow_up_recheck_only")
    context.memory_hints.update(team_assignment=assigned().memory_hints["team_assignment"])
    result, client, _ = run_live(p, context, _review(p, "retain"), "多余的草稿")
    assert len(client.messages) == 1
    assert len(result.structured_artifact.exercise_sessions) == 21 and "均保留" in result.chat_message


def test_revise_must_wait_for_submission_and_echo_only_the_confirmed_edit(continuation):
    p, context = continuation
    context.memory_hints.pop("follow_up_recheck_only")
    context.memory_hints.update(team_assignment=assigned().memory_hints["team_assignment"])
    p.raw_text = "只把首日的第一个动作改到十点半。"
    plan = _training()
    plan["sessions"][0]["start_time"] = "10:30"
    declaration = _review(p, "revise", dates=[DAYS[0]], targets=[dict(date=DAYS[0], start_time="09:30")])
    result, client, _ = run_live(p, context, declaration, call("commit_fitness_plan", plan), "不会被用的文案")
    assert len(client.messages) == 2
    assert result.structured_artifact.planning_audit["changed_dates"] == [DAYS[0]]
    assert "10:30–10:40 坐姿踏步" in result.chat_message


@pytest.mark.parametrize("context", [BlackboardContext(), assigned(False)])
def test_keep_expert_answer_when_it_is_actually_used(context):
    text = "练习安排在上午，最后留出时间做整理拉伸。"
    result, client, _ = run_live(_current(), context, call("commit_fitness_plan", _training()), text)
    assert len(client.messages) == 2 and text in result.chat_message


def test_failed_action_still_gets_an_opportunity_to_correct():
    bad = _training()
    bad["sessions"][0]["exercise"] = "不在动作库的动作"
    result, client, _ = run_live(_current(), assigned(), call("commit_fitness_plan", bad),
                                  call("commit_fitness_plan", _training()), "不会被用的文案")
    assert len(client.messages) == 2
    assert len(result.structured_artifact.exercise_sessions) == 21 and "21" in result.chat_message
