"""Offline team handoff from an explicit period question to a first published menu."""
from copy import deepcopy
from datetime import date
import json
import socket

import pytest

from agents import live_nutrition as nutrition
from core.isolation import IsolationStatus
from core.model_client import ModelCallManager
from core.schemas import BlackboardContext, ExpertResult, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_team_continuity import OfflineClient, _command, _follow, _nutrition, _trace
from tests.test_v2_meal_period import TOOL, command, part, rotation


START = "2027-01-01"
REQUEST = "我每天餐费预算 40 元，主要吃食堂，不吃动物内脏，请帮我排餐单，并把每天三餐的费用算清楚。"
WHEN = "未来五天"
CLEAR = IsolationStatus(frozenset(), frozenset(), frozenset(), frozenset())


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线测试不得联网")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _facts():
    return [dict(kind="budget", quote="每天餐费预算 40 元", hard_budget_rmb=40),
            dict(kind="preference", quote="主要吃食堂", allowed_scenes=["canteen"]),
            dict(kind="avoid", quote="不吃动物内脏", restriction_tags=["animal_offal"])]


def _first(*, facts=None, request=REQUEST, extracted=False):
    client = OfflineClient()
    manager = ModelCallManager(client, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date.fromisoformat(START))
    if extracted:
        client.facts = [dict(path="daily_budget_rmb", quote="每天餐费预算 40 元", value=40, confidence=1)]
    client.nutrition = [
        _command("declare_nutrition_intent", action="choose_period", quote="请帮我排餐单",
                 constraints=_facts() if facts is None else facts),
        "请确认安排几天。",
    ]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=request, plan_start_date=START)))
    assert first.final_plan.meal_plan is None
    assert _nutrition(first).structured_artifact.planning_audit["period_choice_required"]
    client.facts = [dict(path="plan_duration", quote=WHEN, confidence=1, value=5)]
    return (service, client), first


def _submit(quote=WHEN, **overrides):
    values = command(period_days=5, authorization_quote=quote,
                     rotation=[rotation(slot, "canteen") for slot in nutrition.SLOTS])
    return _command(TOOL, **{**values, **overrides})


def _basis(trace, *, result=None, isolated=CLEAR, prior=None):
    result = result or _nutrition(trace)
    restored = ExpertResult.model_validate_json(result.model_dump_json())
    return nutrition.pending_meal_basis(trace.session_id, trace.profile, restored, isolated, prior)


@pytest.mark.parametrize("mode", ["omit", "repeat", "with_ids", "budget_only", "entry_budget", "tag_expansion"])
def test_first_period_choice_survives_team_handoff_and_authorizes_only_current_user(mode):
    request = REQUEST
    facts = _facts()
    if mode == "entry_budget":
        facts = facts[1:]
    if mode == "budget_only":
        facts = facts[:1]
        request = "每天餐费预算 40 元。请帮我排餐单。"
    if mode == "tag_expansion":
        request += "鸡蛋过敏。"
        facts.append(dict(kind="allergy", quote="鸡蛋过敏", food_ids=[], restriction_tags=["egg"]))
    team, first = _first(facts=facts, request=request, extracted=mode == "entry_budget")
    basis = _basis(first)
    assert basis["meals"] == [] and basis["period_choice_required"] is True
    assert set(basis) == {"session_id", "artifact_id", "artifact_version", "daily_budget_rmb", "budget_sources",
                          "period_choice_required", "meals", "constraint_facts"}
    assert basis["daily_budget_rmb"] == 40
    assert basis["budget_sources"][0]["quote"] == "每天餐费预算 40 元"
    assert all(f["kind"] != "budget" and f["source_session_id"] == first.session_id
               for f in basis["constraint_facts"])
    assert not any(key in json.dumps(basis, ensure_ascii=False) for key in (
        "tool_trace", "请确认安排几天", "authorization_quote", "standalone_meals"))
    ctx = BlackboardContext(memory_hints={"previous_published_turn": {"session_id": first.session_id},
                                           "follow_up_meal_basis": basis})
    names = {tool["name"] for tool in nutrition.tool_definitions(ctx)}
    assert not names.intersection({"lookup_meal_plan", "apply_scoped_meal_revision"})
    changes = deepcopy(facts) if mode != "omit" else []
    if mode == "entry_budget":
        changes = _facts()
    if mode == "with_ids":
        for row, old in zip(changes, _nutrition(first).structured_artifact.planning_audit["constraint_facts"]):
            row.update(constraint_id=old["constraint_id"], source_index=old["source_index"])
    second = _follow(team, first, WHEN, _submit(constraints=changes), "已核对。")
    current = _nutrition(second)
    menu = current.structured_artifact
    audit = menu.planning_audit
    assert second.profile.daily_budget_rmb == 40 and second.profile.plan_days == menu.period_days == 5
    assert second.final_plan.meal_plan and len(second.final_plan.meal_plan.daily_plans) == 5
    assert audit["delivery_verified"] and audit["coverage"]["planned_meals"] == 15
    assert audit["source_reference"] == dict(quote=WHEN, source_index=0)
    assert audit["constraint_facts"] == basis["constraint_facts"]
    assert not audit["constraint_events"] and not audit["unresolved_constraints"]
    assert audit["pending_constraints_from"]["artifact_id"] == _nutrition(first).artifact_id
    assert not audit.get("based_on") and not audit.get("period_choice_required")
    assert audit["tool_trace"][0]["result"]["status"] == "calculated"
    assert current.token_usage.llm_calls == 2
    assert all(item.evidence_id.startswith(current.artifact_id) for item in current.evidences)
    assert all(day.budget_passed and day.total_cost_rmb <= 40 and len(day.meals) == 3
               for day in menu.daily_plans.values())
    if mode == "tag_expansion":
        assert all(c["food_id"] != "egg" for day in menu.daily_plans.values() for m in day.meals for c in m.components)
    if mode == "with_ids":
        third = _follow(team, second, "这些数字是怎么估算的？")
        assert third.final_plan.meal_plan == second.final_plan.meal_plan
        assert all(f["source_session_id"] == first.session_id for f in
                   _nutrition(third).structured_artifact.planning_audit["constraint_facts"])


@pytest.mark.parametrize("repeat_new", [True, False])
def test_entry_budget_correction_wins_even_when_old_budget_is_restated(repeat_new):
    team, first = _first()
    text = WHEN + "，每天餐费改成30元。"
    team[1].facts.append(dict(path="daily_budget_rmb", quote="每天餐费改成30元", confidence=1, value=30))
    changes = _facts()
    if repeat_new:
        changes.insert(0, dict(kind="budget", quote="每天餐费改成30元", hard_budget_rmb=30))
    current = _follow(team, first, text, _submit(quote=text, constraints=changes))
    audit = _nutrition(current).structured_artifact.planning_audit
    assert current.profile.daily_budget_rmb == audit["daily_budget_rmb"] == 30
    assert audit["delivery_verified"] and current.final_plan.meal_plan
    assert audit["previous_budget_sources"][0]["hard_budget_rmb"] == 40
    assert all(row["daily_budget_rmb"] == 30 for row in audit["daily_costs"])
    assert all(row.get("hard_budget_rmb") in (None, 30) for row in audit["constraint_events"])


@pytest.mark.parametrize("case", ["assistant", "old_quote", "budget", "scene", "avoidance", "retract", "new_scope",
                                  "wrong_day", "new_budget", "wrong_id"])
def test_failed_restatement_cannot_authorize_or_change_an_old_limit_and_next_try_can_recover(case):
    team, first = _first()
    basis = _basis(first)
    changes = _facts()
    for row, previous in zip(changes, _nutrition(first).structured_artifact.planning_audit["constraint_facts"]):
        row.update(constraint_id=previous["constraint_id"], source_index=0)
    args = _submit(constraints=changes)
    if case == "assistant":
        args["arguments"]["authorization_quote"] = "请确认安排几天"
    elif case == "old_quote":
        args["arguments"]["authorization_quote"] = "请帮我排餐单"
    elif case == "budget":
        changes[0]["hard_budget_rmb"] = 80
    elif case == "scene":
        changes[1]["allowed_scenes"] = ["home"]
    elif case == "avoidance":
        changes[2]["restriction_tags"] = ["egg"]
    elif case == "retract":
        changes[2]["action"] = "retract"
    elif case == "new_scope":
        changes[2]["meal_slot"] = "lunch"
    elif case == "wrong_day":
        args["arguments"].update(start_date="2027-01-08")
    elif case == "new_budget":
        changes[0].update(quote=WHEN, hard_budget_rmb=80)
    elif case == "wrong_id":
        changes[2]["constraint_id"] = changes[1]["constraint_id"]
    failed = _follow(team, first, WHEN, args, args, "已修改预算并核算。")
    result = _nutrition(failed)
    audit = result.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "rejected" and not audit["delivery_verified"]
    assert not failed.final_plan.meal_plan and not result.judgments
    assert audit["constraint_facts"] == basis["constraint_facts"] and audit["daily_budget_rmb"] == 40
    assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
    assert "本轮没有生成餐单" in result.chat_message and "已修改预算" not in result.chat_message
    if case == "budget":
        recovered = _follow(team, failed, WHEN, _submit(), "已按原条件核算。")
        retried = _nutrition(recovered).structured_artifact.planning_audit
        assert recovered.final_plan.meal_plan and retried["delivery_verified"]
        assert retried["constraint_facts"] == basis["constraint_facts"] and retried["daily_budget_rmb"] == 40


@pytest.mark.parametrize("case", ["unverified_quote", "wrong_source", "mismatched_tag", "bad_budget",
                                  "unknown_food", "other_intent", "missing_trace", "extra_meal", "draft",
                                  "unmapped", "isolated", "forged_parent", "fake_tool", "existing_menu"])
def test_pending_basis_replays_original_declaration_and_rejects_unverified_material(case):
    _, first = _first()
    result = _nutrition(first).model_copy(deep=True)
    menu = result.structured_artifact
    audit = menu.planning_audit
    facts = audit["constraint_facts"]
    isolated = CLEAR
    prior = None
    if case == "unverified_quote":
        facts[1]["quote"] = "这一段不在原文中"
    elif case == "wrong_source":
        facts[2]["source_index"] = 4
    elif case == "mismatched_tag":
        facts[2].update(food_ids=["egg"], restriction_tags=["egg"])
    elif case == "bad_budget":
        audit["daily_budget_rmb"] = 70
    elif case == "unknown_food":
        facts[1]["food_ids"] = ["unlisted"]
    elif case == "other_intent":
        audit["turn_intent"]["action"] = "answer_only"
    elif case == "missing_trace":
        audit["tool_trace"] = []
    elif case == "extra_meal":
        menu.daily_plans[START].meals.append(nutrition._make_meal(
            dict(date=START, scene="home", meal_slot="dinner", components=[part("egg", 50)]), set(), []))
    elif case == "draft":
        audit["uncommitted_constraint_update"] = True
    elif case == "unmapped":
        audit["unresolved_constraints"] = [facts[2]["constraint_id"]]
    elif case == "isolated":
        isolated = IsolationStatus(frozenset(), frozenset(), frozenset(), frozenset({"不吃动物内脏"}))
    elif case == "forged_parent":
        facts[1]["source_session_id"] = "unverified_session"
    elif case == "fake_tool":
        audit["tool_trace"][0]["arguments"]["constraints"][1]["allowed_scenes"] = ["home"]
    elif case == "existing_menu":
        prior = dict(meals=[dict(date=START)], constraint_facts=[])
    assert _basis(first, result=result, isolated=isolated, prior=prior) is None


@pytest.mark.parametrize("case", ["draft", "prose"])
def test_first_attempt_can_retry_the_same_window_without_pretending_to_have_an_old_menu(case):
    team, first = _first()
    if case == "draft":
        draft = _submit(rotation=[dict(meal_slot=slot, scene="canteen", components=[part("beef", 1500)])
                                  for slot in nutrition.SLOTS])
    else:
        draft = "首份餐单已经在聊天里排好了。"
    second = _follow(team, first, WHEN, draft, _submit(), "已核对五天。")
    result = _nutrition(second)
    audit = result.structured_artifact.planning_audit
    assert second.final_plan.meal_plan and audit["delivery_verified"]
    assert audit["coverage"]["planned_meals"] == 15
    assert "在聊天里排好了" not in result.chat_message
    if case == "draft":
        assert audit["tool_trace"][0]["result"]["status"] == "needs_revision"
    else:
        assert any(event["kind"] == "answer_guard" for event in audit["tool_trace"])
