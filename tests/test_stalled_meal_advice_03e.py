"""原图和业务工具。核对连续拒收后的只读答疑、旧表和正式发布边界。"""
import pytest

from tests.test_group_discussion_03c import (
    FOOD, _scope, _week, _receipt, _trace, case, run, post, group_thread, offline,
)


def stalled_case():
    c = case(FOOD, text="工作室没有冰箱，帮我按七天安排三餐。")
    c.facts = [_scope(c.text, FOOD, ask_only=False, delivery="team")]
    return c


def failed_submissions(count=3):
    # 引文从未由本人提供，改变条目也不能获得权限。
    return [_week("不可采纳的来源" + str(index)) for index in range(count)]


@pytest.mark.parametrize("follow", [True, False])
def test_stalled_first_delivery_keeps_checked_advice_without_publishing(follow):
    c = stalled_case()
    text = "没有写入餐单。先给你一般参考，留一份常温保存的主食，配料按包装核对。"
    c.roles[FOOD] = failed_submissions() + [post(text)]
    c.replies = [_receipt("还没写入餐单。先看包装标明的保存条件，再挑能带去工作室的食物。")]
    if follow:
        raw = "最近在工作室忙，没地方冷藏。"
        c.facts = [_scope(raw, FOOD, ask_only=True, delivery="team")]
        c.roles[FOOD].insert(0, post("可以先看看包装上的储存条件。"))
        c.replies.insert(0, _receipt("可以带些常温保存的食品。"))
        parent = c.begin(c.srv, raw)
        c.facts = [_scope(c.text, FOOD, ask_only=False, delivery="team")]
        child = _trace(c.srv, c.srv.follow_up_chat(parent.session_id, c.text))
        s = c.srv.store.get(child.session_id)
    else:
        s = run(c)
    row, = s.artifacts
    audit = row.structured_artifact.planning_audit
    logs = audit["tool_trace"]
    assert [t["kind"] for t in logs] == ["tool_call"] * 3 + ["tool_stop", "answer"]
    assert all(t["result"]["status"] == "tool_error" for t in logs[:3])
    assert not audit["delivery_verified"] and not s.published_menu_id and not s.final_plan.meal_plan
    assert row.message_source == "expert" and text in group_thread(s)["cards"][row.artifact_id]["public_text"]
    assert "没有可确认的建议" not in s.final_plan.summary_markdown


@pytest.mark.parametrize("invalid", [post("我已经写入餐单。"), "write"])
def test_stalled_advice_cannot_reopen_write_or_claim_success(invalid):
    c = stalled_case()
    write = _week(c.text)
    first = failed_submissions(1)[0]
    c.roles[FOOD] = [first, first, write if invalid == "write" else invalid, write]
    s = run(c)
    row, = s.artifacts
    trace = row.structured_artifact.planning_audit["tool_trace"]
    assert sum(x.get("kind") == "tool_call" for x in trace) == 2
    assert row.token_usage.llm_calls == 3
    assert not s.final_plan.meal_plan and not s.published_menu_id
    assert "我已经写入餐单" not in str(group_thread(s)) + s.final_plan.summary_markdown


def test_native_stall_removes_business_tools_and_does_not_verify_invented_amounts(monkeypatch):
    import json
    from agents.live_nutrition import Nutritionist
    from core.artifacts import ArtifactSlot, artifact_scope
    from core.model_client import install_manager
    from core.schemas import BlackboardContext, UserHealthProfile
    from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call

    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
    text = "没能写入餐单。请在现场先看配料表，再比较标价。每顿只要999元。"
    replies = [*failed_submissions(), post(text)]
    manager = NativeSyntheticManager([NativeCompletion(tool_calls=[
        native_call(f"call{i}", req["tool"], json.dumps(req["arguments"]))]) for i, req in enumerate(replies)])
    context = BlackboardContext(memory_hints={"group_discussion": {"mode": "plan"}, "group_dialogue": {},
                                               "team_assignment": {"coordinator": "VitaCouncil"}})
    with install_manager(manager), artifact_scope(ArtifactSlot(FOOD, "nutritionist_ref", 1, None)):
        row = Nutritionist().run(UserHealthProfile(raw_text="请排三餐。", plan_start_date="2026-12-30"), context)
    assert manager.native_calls == 4
    assert [fn["function"]["name"] for fn in manager.options[-1]["tools"]] == ["post_to_group"]
    assert "配料表" in row.chat_message and "999" not in row.chat_message
    assert not row.structured_artifact.planning_audit["delivery_verified"] and not row.judgments


def test_uncommitted_avoidance_cannot_be_bypassed_by_a_reference():
    c = stalled_case()
    first = failed_submissions(1)[0]
    first["arguments"]["constraints"] = [dict(kind="allergy", quote="鸡蛋过敏", food_ids=["egg"])]
    c.roles[FOOD] = [first, first, post("先吃鸡蛋。")]
    s = run(c)
    assert not s.final_plan.meal_plan and "先吃鸡蛋" not in str(group_thread(s))
