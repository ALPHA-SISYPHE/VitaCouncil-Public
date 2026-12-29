"""单聊提议的授权边界。仅替换模型返回，专家、发布和工作台使用真实实现。"""
import pytest

from tests.test_local_agenda_03e import SINGLE, _get, workspace
from tests.test_team_continuity import DAYS, _command, _meal, _payload
from tests.test_v2_meal_period import command
from tests.test_v2_team_delivery import _fact
from tests.test_workspace_api import api, _private


def _send(client, line, **options):
    return _private(client.post("/api/experts/nutritionist/turn", headers=SINGLE,
                                json={"profile": {"raw_text": line}, **options})).json()


def test_solo_commission_publishes_verified_meal_without_filling_a_week(workspace):
    client, _, model = workspace
    first = "午饭通常怎么搭配？先不排。"
    model.facts = [_fact("offer_reply", "decline", first)]
    model.nutrition = ["主食可以搭配豆制品。"]
    thread = _send(client, first)["thread_id"]
    assert not _get(client)["entries"]

    raw = "那就只帮我排好明天的午餐。"
    model.facts = [_fact("offer_reply", "accept", raw), _fact("meal_slots", ["lunch"], raw)]
    model.nutrition = [_command("calculate_meal_or_plan", scope="single_meal",
                                authorization_quote=raw, meals=[_meal(DAYS[1])]), "午餐已经核算。"]
    menu = _send(client, raw, thread_id=thread)["result"]["structured_artifact"]
    audit = menu["planning_audit"]
    assert audit["delivery_verified"] and audit["validation_status"] == "incomplete"
    agenda = _get(client)
    assert [(row["date"], row["label"]) for row in agenda["entries"]] == [(DAYS[1], "午餐")]

    question = "只说说换成面食合不合适，不改原来的安排。"
    model.facts = [_fact("offer_reply", "consult", question)]
    model.nutrition = ["面食也可以作为主食。"]
    _send(client, question, thread_id=thread)
    assert _get(client) == agenda


@pytest.mark.parametrize("reply,line", [
    ("button", None),
    ("decline", "不用，我自己会安排。"),
    ("consult", "先说说午饭和晚饭隔多久好。"),
    ("accept", "行，就第一种。"),
])
def test_solo_offer_replies_control_real_publication(workspace, reply, line):
    client, _, model = workspace
    question = "要我帮你提前安排晚餐吗？"
    options = ["安排接下来三天的晚饭", "安排接下来七天的晚饭"]
    model.nutrition = [_command("post_to_group", message="在开工前留出吃饭时间。",
                                offer=dict(service="meals", question=question, options=options))]
    first = _send(client, "这阵子晚上总要加班，晚饭老忘。")
    offer = first["service_offer"]
    assert offer["options"] == options and not _get(client)["entries"]
    follow = {"thread_id": first["thread_id"]}
    if reply == "button":
        line = offer["decline"]
        follow["offer_id"] = offer["id"]
    else:
        model.facts = [_fact("offer_reply", reply, line)]
    model.requests.clear()
    model.extracts.clear()
    # 拒绝或只问建议时，即使专家误用本轮原文请求提交，也不能生成已生效餐次。
    model.nutrition = [_command("calculate_meal_or_plan", **command(
        slots=["dinner"], period_days=3, authorization_quote=line)),
        "已经安排三天的晚饭。" if reply == "accept" else "可以先结合下班时间决定。"]
    result = _send(client, line, **follow)
    rows = _get(client)["entries"]
    if reply == "accept":
        assert [(r["date"], r["label"]) for r in rows] == [(d, "晚餐") for d in DAYS[:3]]
    else:
        assert not rows
        menu = result["result"]["structured_artifact"]
        assert not any(day["meals"] for day in menu["daily_plans"].values())
    if reply != "button":
        assert any(all(text in prompt for text in (question, *options)) for prompt in model.extracts)
    if reply in {"decline", "button"}:
        model.facts = []
        model.requests.clear()
        _send(client, "那吃什么方便？", thread_id=first["thread_id"])
        tools = _payload(model.requests[0][1], "你可以直接自然回答")
        assert "post_to_group" not in {tool["name"] for tool in tools}


@pytest.mark.parametrize("reply,start,slots", [
    ("consult", DAYS[1], ["dinner"]),
    ("accept", "2027-01-10", ["dinner"]),
    ("accept", DAYS[1], ["breakfast", "dinner"]),
    ("accept", DAYS[1], ["dinner"]),
])
def test_solo_tool_must_respect_current_commission(workspace, reply, start, slots):
    client, _, model = workspace
    raw = "午饭和晚饭隔多久好？" if reply == "consult" else "从明天起帮我安排三天的晚饭。"
    model.facts = [_fact("offer_reply", reply, raw)]
    if reply == "accept":
        model.facts.extend([_fact("plan_window", "tomorrow", "明天起"), _fact("plan_duration", 3, "三天"),
                            _fact("meal_slots", ["dinner"], raw)])
    # 引文即便逐字准确，也不能替代执行授权或扩大起始日期和餐次。
    model.nutrition = [_command("calculate_meal_or_plan", **command(
        slots=slots, start_date=start, period_days=3, authorization_quote=raw)), "已核对。"]
    menu = _send(client, raw)["result"]["structured_artifact"]
    rows = _get(client)["entries"]
    if reply == "accept" and start == DAYS[1] and slots == ["dinner"]:
        assert [(row["date"], row["label"]) for row in rows] == [(day, "晚餐") for day in DAYS[1:4]]
    else:
        assert not rows
        assert not any(day["meals"] for day in menu["daily_plans"].values())


@pytest.mark.parametrize("authorized,start", [(False, DAYS[0]), (True, DAYS[0]), (True, DAYS[2])])
def test_solo_publication_needs_both_current_authority_and_selected_start(workspace, authorized, start):
    client, _, model = workspace
    raw = "从后天起给我安排三天晚餐。" if authorized else "晚餐怎样搭配好？"
    # 接待可能漏报咨询性质，工具即使有原话也不能自行补授权。
    model.facts = ([_fact("offer_reply", "accept", raw), _fact("plan_window", "day_after_tomorrow", "后天起"),
                    _fact("plan_duration", 3, "三天"), _fact("meal_slots", ["dinner"], raw)] if authorized else [])
    model.nutrition = [_command("calculate_meal_or_plan", **command(
        slots=["dinner"], start_date=start, period_days=3, authorization_quote=raw)), "晚餐可以搭配豆腐和米饭。"]
    menu = _send(client, raw)["result"]["structured_artifact"]
    expected = DAYS[2:5] if authorized and start == DAYS[2] else []
    assert [(row["date"], row["label"]) for row in _get(client)["entries"]] == [(d, "晚餐") for d in expected]
    assert [d for d, day in menu["daily_plans"].items() if day["meals"]] == expected
