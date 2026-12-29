"""群聊 CLI 离线契约测试。仅用合成回执，禁止访问服务、模型和本机对话。"""
from io import StringIO
from datetime import date
import json
import threading

import httpx
import pytest

from core.group_reply import ReplyTarget
from core.group_thread import group_thread
from core.schemas import ClarificationAnswer, ConditionUpdate, StartChatRequest
from scripts import group_chat as cli


def ack(sid="turn1", status="running", **extra):
    return dict(session_id=sid, status=status, **extra)


def card(body="公开意见。", role="nutritionist", source="expert", status="opinion", **extra):
    check = {"opinion": "opinion", "published": "verified", "draft": "draft",
             "replaced": "draft"}.get(status, "withheld")
    return dict(role=role, source=source, version=1, status=status,
                verification=check, public_text=body, **extra)


def done(text="已答复。", source="team_model", *, sid="turn1", cards=None, **extra):
    return ack(sid, "completed", final_plan=dict(reply_source=source, summary_markdown=text),
               group_thread=dict(protocol=2, cards=cards or {}), **extra)


def offline(*responses, debug=False, interval=0):
    queue = [{"mode": "live"}, *responses]
    sent = []

    def handle(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 8251
        assert request.url.path.startswith("/api/")
        assert not any(key.startswith("x-vita-") or key == "authorization" for key in request.headers)
        if request.method == "POST":
            sent.append((request.url.path, json.loads(request.content)))
        else:
            assert request.url.path == "/api/workspace" or request.url.path.endswith("/snapshot")
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, int):
            return httpx.Response(result, json={"detail": "绝不能输出非公开错误体"})
        return httpx.Response(200, json=result)

    client = cli.ChatClient(8251, transport=httpx.MockTransport(handle), out=StringIO(),
                            err=StringIO(), debug=debug, interval=interval)
    return client, sent


def test_redirected_utf8_turns_real_pointers_and_attribution():
    cards = {"a": card(), "b": card("重新核算。", "fitness_schedule", "tool", "published"),
             "c": card("核验依据。", "risk_auditor", "review")}
    first = done(cards=cards)
    chat, sent = offline(ack(), first, ack("turn2"), done("收到。", "coordinator", sid="turn2"))
    with chat:
        assert cli.run(chat, StringIO("\ufeff你好🍚！\n/reply #2 @行动教练，这样呢？\n")) == 0
    assert sent[0] == ("/api/chat/start", {"profile": {"raw_text": "你好🍚！"}, "mode": "dynamic",
                                         "use_memory": False})
    StartChatRequest.model_validate(sent[0][1])
    assert sent[1] == ("/api/chat/turn1/follow-up",
                       {"text": "@行动教练，这样呢？", "reply_to": {
                           "kind": "expert", "session_id": "turn1", "artifact_id": "a", "version": 1}})
    ReplyTarget.model_validate(sent[1][1]["reply_to"])
    out = chat.log.out.getvalue()
    assert "[用户] #1\n你好🍚！" in out and "[营养师] #2" in out
    assert "[日程工具]" in out and "[风险程序复核]" in out
    assert "[行动教练]" not in out and "[风控专家]" not in out
    assert out.count("[VitaCouncil]") == 2 and "回复 #2" in out
    assert not chat.err.getvalue()


def test_incremental_revisions_and_retractions_preserve_numbers():
    before = ack(group_thread={"protocol": 2, "cards": {"a": card("先核对。", status="draft")}})
    revised = card("新意见。")
    revised["version"] = 2
    newer = ack(group_thread={"protocol": 2, "cards": {"a": card("不能重放", status="replaced"), "b": revised}})
    final = done("**新意见。**", "expert", cards=newer["group_thread"]["cards"])
    chat, sent = offline(ack(), before, before, newer, final, final)
    with chat:
        chat.send("你好")
        chat.wait()
        chat.poll()
        with pytest.raises(cli.ChatError, match="可引用"):
            chat.send("问旧版", reply_to=2)
    output = chat.log.out.getvalue()
    assert "待核对" in output and "第 2 版" in output and "不能重放" not in output
    assert output.count("先核对。") == output.count("新意见。") == output.count("已有新版") == 1
    assert "[VitaCouncil]" not in output and len(sent) == 1


def test_debug_never_leaks_raw_speech_arguments_or_unpublished_claims():
    hidden = "未公开"
    cards = {"a": card(hidden, blocked=True), "b": card(hidden, status="withdrawn"),
             "c": card(hidden, source="unknown"), "d": card(hidden, status="held", urgent_notice="安全提醒。"),
             "e": {k: v for k, v in card().items() if k != "public_text"}}
    trace = [{"kind": "tool_call", "tool": "check_schedule", "arguments": {"raw": hidden}},
             {"kind": "answer", "text": hidden}]
    data = done("仅核对记录。", "checked_summary", cards=cards,
                artifacts=[dict(chat_message=hidden, structured_artifact={"planning_audit": {"tool_trace": trace}})],
                events=[dict(type="expert_message", payload={"chat_message": hidden})],
                dispatch_logs=[dict(step_index=1, action="CALL_EXPERT", reason=hidden)],
                evidences=[dict(evidence_id="ev01", verification_status="VERIFIED", snippet=hidden)],
                total_token_usage=dict(llm_calls=2, total_tokens=12))
    chat, _ = offline(ack(), data, data, debug=True)
    with chat:
        chat.send("核对")
        chat.wait()
        chat.poll()
    out, err = chat.log.out.getvalue(), chat.err.getvalue()
    assert hidden not in out + err and "check_schedule" not in out
    assert "[安全提示]" in out and "[系统核对]" in out and "[营养师]" not in out
    debug = json.loads(err)
    assert debug["tools"] == [{"tool": "check_schedule"}]
    assert debug["usage"]["llm_calls"] == 2
    assert debug["dispatch"][0]["action"] == "CALL_EXPERT"
    assert debug["evidence"][0] == {"evidence_id": "ev01", "verification_status": "VERIFIED"}


def test_alert_is_delivered_on_condition_receipt_and_not_repeated():
    tip = "暂停提示。"
    receipt = ack(immediate_alerts=[tip], activity_paused=True)
    data = done(tip, "safety", immediate_alerts=[tip])
    chat, sent = offline(ack(), receipt, data)
    with chat:
        chat.send("初问")
        chat.send("补充")
        assert tip in chat.log.out.getvalue()
        chat.wait()
    assert sent[1] == ("/api/chat/turn1/condition", {"new_condition_text": "补充"})
    ConditionUpdate.model_validate(sent[1][1])
    assert chat.log.out.getvalue().count(tip) == 1


def test_safety_ack_and_final_message_share_only_identical_paragraphs():
    alerts = ["立即求助。", "请勿驾车。"]
    chat, _ = offline(ack(immediate_alerts=alerts),
                      done("**请暂停运动**\n\n" + "\n\n".join(alerts) + "\n\n留在原地。",
                           "safety", immediate_alerts=alerts))
    with chat:
        chat.send("合成请求")
        assert all(t in chat.log.out.getvalue() for t in alerts)
        chat.wait()
    view = chat.log.out.getvalue()
    assert all(view.count(t) == 1 for t in [*alerts, "请暂停运动", "留在原地。"])


def test_interrupt_quote_and_condition_reference_use_received_index():
    latest = ack(group_thread={"protocol": 2, "cards": {"a": card()}})
    result = done(cards=latest["group_thread"]["cards"],
                  condition_changes=[{"new_condition_text": "其他"}, {"new_condition_text": "补充"}])
    result["group_thread"]["received"] = {"1": "2026-12-28T00:00:00Z"}
    chat, sent = offline(ack(), latest, ack(), result, ack("turn2"))
    with chat:
        chat.send("提问")
        chat.poll()
        chat.send("补充", reply_to=2)
        chat.wait()
        chat.send("接上条", reply_to=3)
    assert sent[1][0].endswith("/condition") and sent[1][1]["reply_to"]["artifact_id"] == "a"
    assert sent[2][1]["reply_to"] == dict(kind="condition", session_id="turn1", change_index=1)


@pytest.mark.parametrize("line,answers", [("甲 | 乙", {"一？": "甲", "二？": "乙"}), ("/skip", None)])
def test_clarify_and_skip(line, answers):
    waiting = ack(status="waiting_clarification", pending_clarification={"questions": ["一？", "二？"]})
    chat, sent = offline(ack(), waiting, ack(), done())
    with chat:
        assert cli.run(chat, StringIO(f"初问\n{line}\n")) == 0
    assert sent[-1] == ("/api/chat/turn1/clarify", {"answers": answers, "skip": answers is None})
    ClarificationAnswer.model_validate(sent[-1][1])
    assert "一？\n二？" in chat.log.out.getvalue()


def test_cancel_before_completion_and_new_topic_drops_old_pointers():
    chat, sent = offline(ack(), ack(), ack(status="failed"), ack("turn2"), done(sid="turn2"))
    with chat:
        cli.run(chat, StringIO("初问\n/interrupt 等下\n/cancel\n/new\n新问题\n"))
        with pytest.raises(cli.ChatError):
            chat.send("引用", 1)
    assert [path.split("/")[-1] for path, _ in sent] == ["start", "condition", "cancel", "start"]
    assert "已停止" in chat.log.out.getvalue()


@pytest.mark.parametrize("line,code", [("问题\n", 1), ("问题\n/cancel\n", 0)])
def test_pipe_exit_status_distinguishes_failure_from_explicit_cancel(line, code):
    chat, _ = offline(ack(), ack(status="failed"))
    with chat:
        assert cli.run(chat, StringIO(line)) == code


def test_disconnected_write_or_stale_reply_never_replayed():
    chat, sent = offline(ack(), httpx.ReadTimeout("非公开"), 409, done(), 422)
    with chat:
        chat.send("初问")
        with pytest.raises(cli.ChatError, match="未自动重发"):
            chat.send("插话")
        with pytest.raises(cli.ChatError, match="状态已改变"):
            chat.send("再补充")
        assert chat.status == "completed"
        with pytest.raises(cli.ChatError, match="检查消息"):
            chat.send("追问")
    assert len(sent) == 4 and "非公开" not in chat.log.out.getvalue() + chat.err.getvalue()


def test_reconnect_only_reads_and_checks_turn(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    chat, sent = offline(ack(), httpx.ConnectError("临时断开"), done(), done("别人的消息", sid="turn2"))
    with chat:
        chat.send("提问")
        chat.wait()
        with pytest.raises(cli.ChatError, match="不符"):
            chat.poll()
    assert len(sent) == 1 and "别人的消息" not in chat.log.out.getvalue()


@pytest.mark.parametrize("port", [0, -1, 65536, True, "127.0.0.1:8080"])
def test_only_loopback_numeric_port(port):
    with pytest.raises(cli.ChatError):
        cli.ChatClient(port)


def test_missing_public_protocol_and_held_summary_cannot_resurrect_opinions():
    old = done("有总答。", cards={"a": card("不能当作公开正文")})
    del old["group_thread"]["protocol"]
    blocked = done("不能当作公开正文", "expert", sid="turn2", cards={"b": card("", status="held")})
    chat, _ = offline(ack(), old, ack("turn2"), blocked)
    with chat:
        cli.run(chat, StringIO("第一问\n第二问\n"))
    out = chat.log.out.getvalue()
    assert "缺少公开发言接口" in out and "有总答。" in out
    assert "不能当作公开正文" not in out


def test_first_snapshot_shows_allowed_replaced_discussion_as_history_only():
    original = card("原建议。", status="replaced")
    updated = card("新建议。", status="published")
    updated["version"] = 2
    data = done(cards={"a": original, "b": updated})
    chat, _ = offline(ack(), data, data)
    with chat:
        chat.send("你好")
        chat.wait()
        chat.poll()
    out = chat.log.out.getvalue()
    assert out.index("已有新版，勿沿用") < out.index("原建议。") < out.index("新建议。")
    assert out.count("原建议。") == 1 and 2 not in chat.log.targets


def test_retired_card_released_for_history_does_not_speak_again_after_withdrawal():
    first = ack(group_thread={"protocol": 2, "cards": {"a": card("最初的餐时。", status="draft")}})
    withdrawn = ack(group_thread={"protocol": 2, "cards": {"a": card("", status="withdrawn")}})
    revised = dict(card("只挪晚饭。", status="published"), version=2,
                   links=[dict(relation="revision", artifact="a")])
    final = done(cards={"a": card("最初的餐时。", status="replaced"), "b": revised})
    chat, _ = offline(ack(), first, withdrawn, final)
    with chat:
        chat.send("排好一起发我")
        chat.wait()
    out = chat.log.out.getvalue()
    assert out.count("最初的餐时。") == 1 and "修订自 #2" in out
    assert "#2 已撤回" in out and 2 not in chat.log.targets and chat.log.numbers["a"] == 2


def test_check_update_and_withdrawal_only_emit_changes():
    before = ack(group_thread={"protocol": 2, "cards": {"a": card("原文。", status="draft"),
                                                         "b": card("讨论。", pending_check=True)}})
    during = ack(group_thread={"protocol": 2, "cards": {"a": card("原文。", status="published"),
                                                         "b": card("讨论。", pending_check=True)}})
    after = done(cards={"a": card("原文。", status="withdrawn"), "b": card("讨论。")})
    chat, _ = offline(ack(), before, during, after)
    with chat:
        chat.send("你好")
        chat.wait()
    out = chat.log.out.getvalue()
    assert "部分依据待确认" in out and "#2 更新为已核验" in out and "#2 已撤回" in out
    assert out.count("原文。") == out.count("讨论。") == 1


def test_interactive_polling_while_stdin_is_open():
    ready = threading.Event()
    published = ack(group_thread={"protocol": 2, "cards": {"a": card("先看这一条。")}})
    chat, sent = offline(ack(), published, ack(), done(cards=published["group_thread"]["cards"]), interval=0.05)

    class Output(StringIO):
        def write(self, text):
            if "先看这一条。" in text:
                ready.set()
            return super().write(text)

    class Input(StringIO):
        def __iter__(self):
            yield "第一条"
            assert ready.wait(2)
            yield "/reply 2 @健康顾问 还有呢？"

    chat.log.out = Output()
    with chat:
        assert cli.run(chat, Input(), interactive=True) == 0
    assert sent[-1][0].endswith("/condition")
    assert sent[-1][1]["new_condition_text"] == "@健康顾问 还有呢？"
    assert sent[-1][1]["reply_to"]["artifact_id"] == "a"


def test_expired_session_can_start_new_without_replaying():
    chat, sent = offline(ack(), 404, ack("turn2"), done(sid="turn2"))
    with chat:
        chat.send("第一条")
        with pytest.raises(cli.ChatError, match="会话不存在"):
            chat.poll()
        with pytest.raises(cli.ChatError, match="已过期"):
            chat.send("追问")
        chat.new_topic()
        chat.send("新问题")
        chat.wait()
    assert [path for path, _ in sent] == ["/api/chat/start", "/api/chat/start"]


def test_real_projection_pause_and_response_link_are_consumed_without_raw_replay():
    def row(key, role, text):
        return dict(artifact_id=key, expert_id=role, artifact_version=1, message_source="expert",
                    token_usage={"llm_calls": 1}, chat_message=text, structured_artifact={})

    first = row("a", "nutritionist", "先确认是哪一餐。")
    second = row("b", "fitness_schedule", "我来核对时间。")
    state = dict(mode="dynamic", status="running",
                 entry_profile=dict(coordinator=True, interactive=True, dialogue_protocol=2),
                 artifacts=[first], events=[dict(type="expert_message", payload=first)])
    live = ack(group_thread=group_thread(state))
    pending = ack(group_thread=group_thread(dict(state, pending_conditions=[{}])))
    state["artifacts"].append(second)
    state["events"].append(dict(type="expert_message", payload=second))
    state["dispatch_logs"] = [dict(result_artifact_id="b", target_expert="fitness_schedule",
                                   coordination=dict(responding_to=["a"]))]
    result = done()
    result["group_thread"] = group_thread(dict(state, status="completed", final_plan=result["final_plan"]))
    chat, _ = offline(ack(), live, ack(), pending, result)
    with chat:
        chat.send("你好")
        chat.poll()
        chat.send("再补一句")
        chat.wait()
    out = chat.log.out.getvalue()
    assert out.count("先确认是哪一餐。") == 1
    assert "#2 暂停沿用" in out and "回应 #2" in out
    assert "我来核对时间。" in out and chat.log.targets[2]["artifact_id"] == "a"


def test_one_missing_information_notice_per_turn_and_natural_names():
    risk = card("先核实一下。", role="risk_auditor", pending_check=True)
    cards = {"a": risk, "b": card("能先给你两个选择。", pending_check=True,
                                  links=[dict(relation="response", artifact="a")]),
             "c": card("我会等新的情况。", role="fitness_schedule", pending_check=True)}
    before = ack(group_thread={"protocol": 2, "cards": {"a": risk}})
    first = done(cards=cards)
    second = done("先核实一下。", "expert", sid="turn2", cards={"d": risk})
    chat, sent = offline(ack(), before, first, ack("turn2"), second)
    with chat:
        cli.run(chat, StringIO("@健康顾问 你好\n@风控专家 接着说\n"))
    assert sent[0][1]["profile"]["raw_text"] == "@健康顾问 你好"
    assert sent[1][1]["text"] == "@风控专家 接着说"
    out = chat.log.out.getvalue()
    assert out.count("部分依据待确认") == 2 and out.count("[健康顾问]") == 2
    assert "[风控专家]" not in out and "· 专业意见" not in out
    assert "[健康顾问] #2\n先核实一下。" in out and "[营养师] #3 · 回应 #2" in out
    assert out.count("我会等新的情况。") == 1


def test_multiple_cards_pause_together_without_losing_message_numbers():
    cards = {"a": card(), "b": card("再补一句。", role="risk_auditor")}
    before = ack(group_thread={"protocol": 2, "cards": cards})
    paused = {k: dict(v, verification="withheld", public_text="") for k, v in cards.items()}
    during = ack(group_thread={"protocol": 2, "cards": paused})
    chat, _ = offline(ack(), before, during, done(cards=cards))
    with chat:
        chat.send("你好")
        chat.wait()
    out = chat.log.out.getvalue()
    assert out.count("暂停沿用") == 1 and "#2、#3 暂停沿用" in out
    assert out.count("公开意见。") == 1 and out.count("再补一句。") == 1
    assert {2, 3} <= chat.log.targets.keys()


def test_pipe_ends_at_clarification_without_silent_skip():
    chat, sent = offline(ack(), ack(status="waiting_clarification", pending_clarification={"questions": ["还要吗？"]}))
    with chat:
        assert cli.run(chat, StringIO("提问\n")) == 2
    assert len(sent) == 1 and "未自动跳过" in chat.err.getvalue()


def test_explicit_wait_timeout_does_not_send_the_next_line():
    chat, sent = offline(ack(), ack())
    with chat, pytest.raises(TimeoutError):
        cli.run(chat, StringIO("第一问\n第二问\n"), timeout=0)
    assert len(sent) == 1 and chat.status == "running"


def test_background_read_never_blocks_quit_or_publishes_stale_result():
    reading, cancelled = threading.Event(), threading.Event()
    observed = []

    def handle(request):
        path = request.url.path
        observed.append(path)
        if path == "/api/workspace":
            return httpx.Response(200, json={"mode": "live"})
        if path.endswith("/start"):
            return httpx.Response(200, json=ack())
        if path.endswith("/cancel"):
            cancelled.set()
            return httpx.Response(200, json=ack(status="failed"))
        reading.set()
        assert cancelled.wait(2)
        return httpx.Response(200, json=done("不能显示这条迟到的结果"))

    class Input(StringIO):
        def __iter__(self):
            yield "第一问"
            assert reading.wait(2)
            yield "/quit"

    out = StringIO()
    with cli.ChatClient(8251, transport=httpx.MockTransport(handle), out=out, interval=0.01) as chat:
        assert cli.run(chat, Input(), interactive=True) == 0
    assert cancelled.is_set() and observed[-1].endswith("/cancel") and "迟到" not in out.getvalue()


def test_native_line_editing_defers_ordinary_output_but_allows_follow_up(monkeypatch):
    typing = threading.Event()

    class Console(StringIO):
        def isatty(self):
            return True

    class Input(Console):
        def __iter__(self):
            yield "先问"
            assert typing.wait(2)
            assert "第一轮结束。" not in chat.log.out.getvalue()
            yield "追问🙂"

    def editing(out):
        typing.set()
        return True

    monkeypatch.setattr(cli, "_editing_line", editing)
    chat, sent = offline(ack(), done("第一轮结束。"), ack("turn2"), done(sid="turn2"), interval=0.01)
    chat.log.out = Console()
    with chat:
        assert cli.run(chat, Input()) == 0
    assert sent[1] == ("/api/chat/turn1/follow-up", {"text": "追问🙂"})
    assert chat.log.out.getvalue().count("第一轮结束。") == 1
    assert "[用户] #3\n追问🙂" in chat.log.out.getvalue()


def test_unseen_clarification_during_native_input_preserves_original_condition():
    pending = ack(status="waiting_clarification", pending_clarification={"questions": ["还要吗？"]})
    chat, sent = offline(ack(), pending, ack(status="waiting_clarification"), pending, ack(), done())
    with chat:
        chat.send("你好")
        chat.poll()
        cli.command(chat, "先补充其他情况。", interactive=True, unseen_question=True)
        assert chat.log.questions == ("还要吗？",)
        chat.send("要")
        chat.wait()
    assert sent[1] == ("/api/chat/turn1/condition", {"new_condition_text": "先补充其他情况。"})
    assert sent[2] == ("/api/chat/turn1/clarify", {"answers": {"还要吗？": "要"}, "skip": False})


def test_urgent_states_are_not_delayed_during_input():
    assert cli._urgent(ack(immediate_alerts=["立即提醒"]))
    assert cli._urgent(ack(activity_paused=True))
    assert cli._urgent(done(cards={"a": card("", status="withdrawn")}))
    assert not cli._urgent(done(cards={"a": card()}))


def partial_menu(**changes):
    menu = card("晚餐候选时间为 19:00。", status="published", meals=[
        {"slot": "lunch", "pending": False}, {"slot": "dinner", "pending": True}])
    menu["verification"] = "partial"
    return {**menu, **changes}


@pytest.mark.parametrize("source,author", [("expert", "营养师"), ("tool", "餐单工具"), ("review", "餐单程序复核")])
def test_partial_menu_warns_before_original_words_and_keeps_source(source, author):
    result = done(cards={"a": partial_menu(source=source)})
    chat, _ = offline(ack(), result, result)
    with chat:
        chat.send("核对一下")
        chat.wait()
        chat.poll()
    out = chat.log.out.getvalue()
    assert f"[{author}] #2 · 餐食已核对，部分餐时待定" in out
    assert out.index("请勿按候选时间执行") < out.index("晚餐候选时间为 19:00。")
    assert out.count("19:00") == 1 and "已核验" not in out
    assert cli._urgent(result)


@pytest.mark.parametrize("changes", [
    {"role": "risk_auditor"}, {"role": "fitness_schedule"}, {"status": "opinion"},
    {"status": "draft"}, {"status": "replaced"}, {"status": "held"}, {"blocked": True},
    {"source": "other"}, {"meals": None}, {"meals": []}, {"meals": [{"pending": False}]},
    {"meals": [{"pending": 1}]}, {"meals": [{"pending": "true"}]}, {"meals": [{"pending": True}, None]},
    {"verification": "verified"}, {"verification": "opinion"}, {"verification": "draft"},
])
def test_invalid_partial_pair_is_not_published_or_quotable(changes):
    chat, _ = offline(ack(), done(cards={"a": partial_menu(**changes)}))
    with chat:
        chat.send("时间呢")
        chat.wait()
    out = chat.log.out.getvalue()
    assert "19:00" not in out and "餐食已核对" not in out and "已核验" not in out
    assert all(t.get("artifact_id") != "a" for t in chat.log.targets.values())


def test_draft_becoming_partial_warns_on_same_number_and_can_be_withdrawn():
    draft = partial_menu(status="draft", verification="draft")
    start = ack(group_thread={"protocol": 2, "cards": {"a": draft}})
    result = done(cards={"a": partial_menu()})
    withdrawn = done(cards={"a": partial_menu(status="withdrawn", verification="withheld")})
    chat, _ = offline(ack(), start, result, withdrawn)
    with chat:
        chat.send("核对")
        chat.wait()
        assert chat.log.targets[2]["artifact_id"] == "a"
        chat.poll()
    out = chat.log.out.getvalue()
    assert out.count("晚餐候选时间为 19:00。") == 1
    assert "#2 更新为餐食已核对，部分餐时待定" in out and "#2 已撤回" in out
    assert 2 not in chat.log.targets


@pytest.mark.parametrize("old_state,combine", [("replaced", True), ("withdrawn", False), ("held", False)])
def test_only_confirmed_opinion_revision_is_shown_next_to_the_new_reply(old_state, combine):
    first = card("先商量一下。", role="fitness_schedule", discussion=True)
    second = card("可以这样安排。", discussion=True, links=[dict(relation="response", artifact="a")])
    start = ack(group_thread={"protocol": 2, "cards": {"a": first, "b": second}})
    revised = card("我再补充一点。", role="fitness_schedule", discussion=True, links=[
        dict(relation="response", artifact="b"), dict(relation="revision", artifact="a")])
    revised["version"] = 2
    archived = card("先商量一下。", role="fitness_schedule", status=old_state)
    result = done(cards={"a": archived, "b": second, "c": revised})
    chat, _ = offline(ack(), start, result)
    with chat:
        chat.send("一起讨论下")
        chat.wait()
    out = chat.log.out.getvalue()
    assert out.count("先商量一下。") == 1 and "回应 #3" in out
    assert 2 not in chat.log.targets and chat.log.targets[4]["version"] == 2
    if combine:
        assert "[行动教练] #4 · 回应 #3 · 更新 #2，请勿沿用旧建议" in out
        assert "[系统]" not in out and "第 2 版" not in out
    else:
        assert f"[系统]\n#2 {cli.WITHHELD[old_state]}，请勿沿用。" in out


DAY = "2027-01-04"


def published_plan():
    meals = []
    linked = []
    for i, (slot, hour, name, cost) in enumerate([
        ("breakfast", "07", "小米粥一碗", 4.12), ("lunch", "12", "鸡肉饭一份", 9.40),
        ("dinner", "18", "青菜面一份", 8.00),
    ]):
        start, end = hour + ":00", hour + ":30"
        meals.append(dict(start_time=start, end_time=end, meal_slot=slot, meal_kind="catalog",
                          serving={"title": name[:2], "order": name}, scene="canteen" if i == 1 else "home",
                          foods=["原料清单"], cost_rmb=cost, recorded=False))
        linked.append(dict(date=DAY, index=i, start=start, end=end, slot=slot, pending=False, cost=cost, title=name[:2]))
    action = dict(date=DAY, start_time="19:00", end_time="19:20", day_of_week="Mon", label="散步",
                  is_fixed=False, guide={"effort": "轻松", "cue": "走到一半折返。"})
    cards = {"food": card("本轮菜单。", status="published", meals=linked),
             "move": card("本轮活动。", role="fitness_schedule", status="published",
                          actions=[dict(date=DAY, start="19:00", end="19:20", title="散步")])}
    result = done(cards=cards, artifacts=[dict(chat_message="未发布候选")], available_menu={"candidate": "旧菜单"})
    result["final_plan"].update(
        meal_plan=dict(period_days=1, daily_plans={DAY: dict(meals=meals, total_cost_rmb=21.52,
                                                            known_cost_subtotal_rmb=21.52, daily_budget_rmb=30)}),
        exercise_and_schedule=dict(period_days=1, daily_totals={DAY: {}}, exercise_sessions=[action]),
        canteen_checks=[dict(date=DAY, meal_slot="lunch", start_time="12:00", end_time="12:30")],
    )
    return result


def test_plan_read_only_prices_serving_and_exact_canteen_notice():
    result = published_plan()
    chat, sent = offline(ack(), result, result)
    with chat:
        cli.run(chat, StringIO("排一下\n/plan\n/refresh\n/plan\n"))
    out = chat.log.out.getvalue()
    assert len(sent) == 1 and out.count("输入 /plan") == 1 and out.count("[本轮计划]") == 2
    for line in ("小米粥一碗", "鸡肉饭一份", "青菜面一份", "全天餐费预计 21.52 元", "请先确认食堂 12:00",
                 "19:00–19:20（20 分钟）", "散步", "走到一半折返。"):
        assert out.count(line) == 2
    assert "原料清单" not in out and "未发布候选" not in out and "旧菜单" not in out
    result["final_plan"]["canteen_checks"][0]["end_time"] = "12:45"
    assert "请先确认食堂" not in cli.plan_text(result)[1]
    assert "已过期，仅供回看" in cli.plan_text(result, today=date(2027, 1, 5))[1]


def test_plan_is_cleared_on_new_turn_and_topic_without_fallback():
    chat, sent = offline(ack(), published_plan(), ack("turn2"), done(sid="turn2"))
    with chat:
        chat.send("先安排")
        chat.wait()
        chat.send("继续")
        chat.show_plan()
        chat.wait()
        chat.show_plan()
        chat.new_topic()
        chat.show_plan()
    out = chat.log.out.getvalue()
    assert len(sent) == 2 and "还未结束" in out and "本轮没有" in out and "小米粥" not in out


@pytest.mark.parametrize("reason", [
    "held", "withdrawn", "blocked", "superseded", "quarantine", "pending", "mismatch", "overcharge",
    "wrong-period", "protocol", "forced", "expired", "duplicate", "draft", "alert", "safety",
])
def test_plan_rejects_unreleased_stale_ambiguous_or_inconsistent_food(reason):
    result = published_plan()
    plan = result["final_plan"]
    cards = result["group_thread"]["cards"]
    if reason in ("held", "withdrawn", "draft"):
        cards["food"]["status"] = reason
    elif reason == "blocked":
        cards["food"]["blocked"] = True
    elif reason == "superseded":
        result["superseded"] = ["food"]
    elif reason == "quarantine":
        plan["quarantine_notes"] = ["不应复述的未经核实主张"]
    elif reason == "pending":
        result["pending_changes"] = ["原始变更内容"]
    elif reason == "mismatch":
        cards["food"]["meals"][0]["start"] = "07:01"
    elif reason == "overcharge":
        plan["meal_plan"]["daily_plans"][DAY]["total_cost_rmb"] = 20
    elif reason == "wrong-period":
        plan["meal_plan"]["period_days"] = 7
    elif reason == "protocol":
        del result["group_thread"]["protocol"]
    elif reason == "forced":
        plan["prior_plan_session_id"] = "another"
    elif reason == "expired":
        result["expired"] = True
    elif reason == "duplicate":
        cards["other"] = cards["food"]
    elif reason == "alert":
        result["immediate_alerts"] = ["安全提醒"]
    elif reason == "safety":
        plan["reply_source"] = "safety"
    label, text = cli.plan_text(result)
    assert not label and all(item not in text for item in ("小米粥", "散步", "21.52", "未经核实主张", "原始变更内容"))


def test_verified_dishes_survive_localized_pending_time_but_no_candidate_clock_or_movement():
    result = published_plan()
    plan = result["final_plan"]
    meals = plan["meal_plan"]["daily_plans"][DAY]["meals"]
    meals[1]["pending_time"] = "与原时间 12:00 冲突"
    plan["unresolved_conflicts"] = [{"code": "SCHEDULE_COLLISION", "localized": True}]
    source = result["group_thread"]["cards"]["food"]
    source["verification"] = "partial"
    source["meals"][1]["pending"] = True
    title, text = cli.plan_text(result)
    assert title == "餐单" and "餐时待定" in text and "鸡肉饭一份" in text and "21.52" in text
    assert "12:00" not in text and "12:30" not in text and "散步" not in text
    plan["unresolved_conflicts"][0]["localized"] = False
    assert "鸡肉饭" not in cli.plan_text(result)[1]


def test_exercise_stop_never_releases_motion_and_only_explicitly_independent_meals():
    result = published_plan()
    plan = result["final_plan"]
    plan.update(exercise_stop="本轮暂停活动。", reply_source="safety")
    assert "本轮暂停活动。" in cli.plan_text(result)[1]
    assert not cli.plan_text(result)[0]
    plan["independent_meals"] = True
    assert not cli.plan_text(result)[0]
    plan["exercise_and_schedule"] = None
    label, text = cli.plan_text(result)
    assert label == "餐单" and "小米粥" in text and "散步" not in text and "独立核对" in text
    plan["risk_redlines"] = ["另有安全限制。"]
    assert not cli.plan_text(result)[0]


def test_external_meals_unknown_and_combined_record_are_not_estimated_or_counted_twice():
    result = published_plan()
    menu = result["final_plan"]["meal_plan"]["daily_plans"][DAY]
    for i in (0, 1):
        menu["meals"][i].update(meal_kind="external", serving=None, cost_rmb=None, scene="external")
        result["group_thread"]["cards"]["food"]["meals"][i].update(cost=None, title=None)
    menu.update(total_cost_rmb=None, known_cost_subtotal_rmb=8.00)
    text = cli.plan_text(result)[1]
    assert "费用未知" in text and "已知餐费小计预计 8.00 元" in text and "全天餐费" not in text
    menu.update(payment_groups=[dict(date=DAY, meal_slots=["breakfast", "lunch"], amount_rmb=11.2)],
                total_cost_rmb=19.2, known_cost_subtotal_rmb=19.2)
    text = cli.plan_text(result)[1]
    assert "早餐、午餐合并实付 11.20 元" in text and "全天餐费预计 19.20 元" in text
    assert "费用未知" not in text and "小米粥" not in text and "鸡肉饭" not in text


def test_background_is_opt_in_but_non_background_review_remains_visible():
    cards = {"risk": card("仅供复核。", role="risk_auditor", risk_basis=False, background=True),
             "food": card("前台回执。", source="review", status="published"),
             "move": card("复核原安排。", role="fitness_schedule", source="review", background=True)}
    chat, sent = offline(ack(), done(cards=cards))
    with chat:
        chat.send("核对菜单")
        chat.wait()
        before = chat.log.out.getvalue()
        assert "前台回执" in before and "复核原安排" not in before and "仅供复核" not in before
        assert "部分依据待确认" not in before
        cli.command(chat, "/reviews", interactive=True)
    out = chat.log.out.getvalue()
    assert len(sent) == 1 and "仅供复核" in out and "安全依据待核实，不能视为放行" in out
    assert "复核原安排" in out and "[日程程序复核]" in out


@pytest.mark.parametrize("flag", [
    {"pending_check": True}, {"urgent_notice": "提醒"}, {"links": [{"relation": "response"}]},
    {"links": [{"relation": "conflict"}]}, {"links": [{"relation": "revision"}]},
])
def test_background_never_hides_explicit_dispatch_links_or_warnings(flag):
    chat, _ = offline(ack(), done(cards={"a": card("必须保留", background=True, **flag)}))
    with chat:
        chat.send("你好")
        chat.wait()
    assert "必须保留" in chat.log.out.getvalue()


def test_review_publication_and_retraction_keep_number_and_never_resurrect_stale_message():
    first = ack(group_thread={"protocol": 2, "cards": {"a": card("本轮回放", status="draft", background=True)}})
    second = ack(group_thread={"protocol": 2, "cards": {"a": card("本轮回放", status="published", background=True)}})
    chat, _ = offline(ack(), first, second, done(cards={"a": card("", status="withdrawn", background=True)}))
    with chat:
        chat.send("你好")
        chat.poll()
        chat.show_reviews()
        chat.wait()
        chat.show_reviews()
    out = chat.log.out.getvalue()
    assert out.count("本轮回放") == 1 and "#2 更新为已核验。" in out and "#2 已撤回" in out
    assert 2 not in chat.log.targets


def test_prior_payment_for_unplanned_slots_is_not_split_or_added_twice():
    result = published_plan()
    menu = result["final_plan"]["meal_plan"]["daily_plans"][DAY]
    menu.update(meals=menu["meals"][2:], total_cost_rmb=20, known_cost_subtotal_rmb=20, actual_spend_rmb=12,
                payment_groups=[dict(date=DAY, meal_slots=["breakfast", "lunch"], amount_rmb=12)])
    food = result["group_thread"]["cards"]["food"]
    food["meals"] = [dict(food["meals"][2], index=0)]
    text = cli.plan_text(result)[1]
    assert "早餐、午餐合并实付 12.00 元" in text and "全天餐费预计 20.00 元" in text
    assert "鸡肉饭" not in text and "青菜面" in text
    menu["actual_spend_rmb"] = 20
    assert not cli.plan_text(result)[0]


@pytest.mark.parametrize("reason", ["wrong-day", "conflict", "held", "recorded", "fixed"])
def test_activity_errors_do_not_remove_separately_published_menu(reason):
    result = published_plan()
    fitness = result["final_plan"]["exercise_and_schedule"]
    entry = fitness["exercise_sessions"][0]
    card = result["group_thread"]["cards"]["move"]
    if reason == "wrong-day":
        entry["day_of_week"] = "Sun"
    elif reason == "conflict":
        entry.update(start_time="12:00", end_time="12:20")
        card["actions"][0].update(start="12:00", end="12:20")
    elif reason == "held":
        card.update(status="held", verification="withheld", public_text="")
    elif reason == "recorded":
        fitness["activity_log"] = [dict(date=DAY, replaces_start_time="19:00")]
    else:
        entry["is_fixed"] = True
    title, text = cli.plan_text(result)
    assert title == "餐单" and "散步" not in text and "鸡肉饭" in text
