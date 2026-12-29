"""Independent HTTP is replaced only at the model boundary. Drive the actual graph and registry."""
import json
import socket
from threading import Event

import pytest

from core.model_client import ChatCompletion, ModelCallManager
from core.profile_extract import budget_quote
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from core.team_dialogue import _supported_numbers, change_scope, question, write_team_reply
from tests.test_team_continuity import OfflineClient, _command, _week, _trace, START, FIRST, DAYS, _changed
from tests.test_v2_team_delivery import _fact, RISK, FOOD, MOVE


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block(*_, **__):
        pytest.fail("no network access in the integration harness")
    monkeypatch.setattr(socket.socket, "connect", block)


class Team(OfflineClient):
    def __init__(self):
        super().__init__()
        self.summary = []
        self.after = []
        self.pause_role = None
        self.arrived, self.resume = Event(), Event()
        self.questions = []

    def complete(self, messages, *, timeout):
        prompt = messages[0]["content"]
        if prompt.startswith("只读用户原话"):
            self.extracts.append(prompt)
            result = ChatCompletion(json.dumps({"facts": self.facts, "uncertainties": self.questions},
                                               ensure_ascii=False), 11, 7)
            self.wait_if("entry")
            return result
        if prompt.startswith("你是健康专家团"):
            self.summary.append(json.loads(messages[-1]["content"]))
            self.wait_if("writer")
            data = self.after.pop(0) if self.after else dict(reply="意见整理好了。", meals=0, activities=0, pending=[])
            return ChatCompletion(json.dumps(data, ensure_ascii=False), 18, 12)
        output = super().complete(messages, timeout=timeout)
        self.wait_if(self.requests[-1][0])
        return output

    def wait_if(self, role):
        if self.pause_role == role:
            self.pause_role = None
            self.arrived.set()
            assert self.resume.wait(15), "test did not release model"

    def service(self, inline=True):
        return EngineService(model_manager=ModelCallManager(self, max_retries=0, extract_profile=True),
                             clock=lambda: START, runner=InlineRunner() if inline else None,
                             team_writer=write_team_reply, clarification_timeout=None)

    def scope(self, raw, roles=(FOOD, MOVE), **options):
        self.facts = [_fact("team_scope", {"roles": list(roles), "primary": roles[0],
                       "safety": "screened", "coupled": False, **options}, raw)]


def test_final_uses_a_real_metered_call_and_assigns_the_actual_subquestions():
    client = Team()
    raw = "作息怎么调整？也说说下午茶怎么选。"
    client.scope(raw, (MOVE, FOOD), tasks={MOVE: "作息怎么调整", FOOD: "下午茶怎么选"}, ask_only=True)
    client.nutrition = ["下午茶按饭点选。"]
    client.fitness = ["起床时间先固定。"]
    client.after = [dict(reply="先固定起床时间，再按晚饭时间选下午茶。", meals=0, activities=0, pending=[])]
    service = client.service()
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    assert len(client.summary) == 1
    assert trace.total_token_usage.llm_calls == 4
    assert trace.final_plan.reply_source == "team_model"
    assert trace.final_plan.summary_markdown == "先固定起床时间，再按晚饭时间选下午茶。"
    assert [a.expert_id for a in trace.artifacts] == [MOVE, FOOD]
    for index, task in enumerate(("作息怎么调整", "下午茶怎么选")):
        messages = client.requests[index][1]
        brief = next(m["content"] for m in messages if m["content"].startswith("这次是团队协作"))
        assert json.loads(brief.split("\n", 1)[1])["focus_quote"] == task
        assert messages[-1]["content"] == raw


@pytest.mark.parametrize("bad", [
    {}, {"reply": "全都准备好了", "meals": 90, "activities": 0, "pending": []},
    {"reply": "明天 23:58 去开会", "meals": 21, "activities": 0, "pending": []},
    {"reply": "训练已经安排", "meals": 21, "activities": 0, "pending": []},
])
def test_writer_cannot_override_a_checked_menu_or_claim_a_missing_plan(bad):
    client = Team()
    client.scope(FIRST)
    client.nutrition = [_week(), "配好了。"]
    client.after = [bad]
    service = client.service()
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert client.summary and client.summary[0]["核对"]["meals"] == 21
    assert trace.final_plan.reply_source == "checked_summary"
    assert "21" in trace.final_plan.summary_markdown
    assert "23:58" not in trace.final_plan.summary_markdown and "训练已经" not in trace.final_plan.summary_markdown
    assert sum(len(d.meals) for d in trace.final_plan.meal_plan.daily_plans.values()) == 21


def test_live_change_stops_the_old_advice_and_delivers_independent_checked_meals():
    client = Team()
    client.scope(FIRST, coupled=True)
    client.pause_role = "fitness"
    client.nutrition = [_week(), "餐单核算好了。"]
    client.fitness = ["照原定的长距离快走。", "先不排需要脚踝负重的活动。"]
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(12), service.get_trace(sid).dispatch_logs
        before = service.snapshot(sid)
        assert before.status == "running" and before.final_plan is None
        assert len(before.available_menu["daily_plans"]) == 7
        added = "我右脚踝刚扭了，走路还不利索，吃的照旧吧。"
        impact = dict(domains=["safety", "movement"], diet="independent")
        client.facts = [_fact("change_scope", impact, added), _fact("constraints", [added], added)]
        obs = dict(domain="ankle", source_path="constraints.0", source_value=added,
                   subject="self", timing="current", polarity="present")
        client.risk = [_command("validate_health_observations", observations=[obs]), "先暂停脚踝负重。"]
        client.after = [dict(reply="餐单已经核算，运动先暂停。", meals=21, activities=0, pending=[])]
        ack = service.update_condition(sid, added)
        assert ack.activity_paused and ack.pending_changes == [added]
        assert not hasattr(ack, "available_menu")
    finally:
        client.resume.set()
    trace = service.wait(sid, 12)
    assert trace.status == "completed", trace.dispatch_logs
    assert all("长距离快走" not in row.chat_message for row in trace.artifacts)
    assert [s.target_expert for s in trace.dispatch_logs if s.target_expert][:3] == [FOOD, MOVE, RISK]
    assert [r.expert_id for r in trace.artifacts].count(FOOD) == 1, trace.dispatch_logs
    assert trace.final_plan.meal_plan is not None, trace.dispatch_logs
    assert trace.final_plan.meal_plan.model_dump(mode="json") == before.available_menu
    assert trace.final_plan.exercise_and_schedule is None or not trace.final_plan.exercise_and_schedule.exercise_sessions
    assert any("只改变运动限制" in s.reason for s in trace.dispatch_logs)
    assert "ANKLE_SPRAIN" in next(a.structured_artifact.risk_flags for a in trace.artifacts if a.expert_id == RISK)


@pytest.mark.parametrize("reply,expected_source", [
    ("你刚看的21餐都在，点开餐单就能看每天吃什么。", "team_model"),
    ("三餐保留了。也可以继续快走。", "checked_summary"),
    ("你可以恢复训练了。", "checked_summary"),
    ("不改原来的晚饭，吃完步行就能赶到会场。", "checked_summary"),
])
def test_interrupted_meals_and_reviewed_stop_survive_every_final_writer(reply, expected_source):
    client = Team()
    client.scope(FIRST, coupled=True)
    client.pause_role = "fitness"
    added = "等一下，下车时脚崴了一下，踩地疼，先别给我排运动，饭还照旧。"
    client.nutrition = [_week(), "一周餐费已核对。"]
    client.fitness = ["先去快走。", _command("check_exercise_red_flags",
                      findings=[dict(symptom="acute_injury", subject="self", status="current",
                                     quote="脚崴了一下，踩地疼", source_index=1)],
                      ongoing=True, exercise_triggered=False, rest_improved=False), "照常训练。"]
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(12)
        menu = service.snapshot(sid).available_menu
        client.facts = [_fact("change_scope", dict(domains=["movement", "safety"], diet="independent"), added),
                        _fact("constraints", [added], added)]
        obs = dict(domain="ankle", source_path="constraints.0", source_value=added,
                   subject="self", timing="current", polarity="present")
        client.risk = [_command("validate_health_observations", observations=[obs]), "先不负重。"]
        client.after = [dict(reply=reply, meals=21, activities=0, pending=[])]
        service.update_condition(sid, added)
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    plan = trace.final_plan
    assert plan and "j_fitness_red_flag" in plan.adopted_judgment_ids, trace.dispatch_logs
    assert plan.exercise_stop == "请暂停运动并及时就医。"
    action = next(row for row in trace.artifacts if row.expert_id == MOVE)
    assert action.token_usage.llm_calls == 1
    assert client.fitness == ["照常训练。"]
    assert plan.independent_meals is True
    assert plan.meal_plan.model_dump(mode="json") == menu
    assert not plan.exercise_and_schedule.exercise_sessions
    assert plan.summary_markdown.startswith("**请暂停运动并及时就医。**")
    if expected_source == "team_model":
        assert "就医评估不必等到症状加重。" in plan.summary_markdown
        assert all(note in plan.summary_markdown for note in plan.uncertainty_clinic_list)
    assert "继续快走" not in plan.summary_markdown and "恢复训练" not in plan.summary_markdown
    assert plan.reply_source == expected_source
    assert client.summary[0]["核对"]["exercise_stop"] == plan.exercise_stop
    assert client.summary[0]["核对"]["independent_meals"]
    assert client.summary[0]["核对"]["days_with_meals"] == 7
    assert client.summary[0]["专业意见仅供解释"] == []
    assert service.snapshot(sid).final_plan.model_dump(mode="json") == plan.model_dump(mode="json")


@pytest.mark.parametrize("text,ok", [
    ("早上7:30，合计198.10元。", True),
    ("07：30 和 18:10 两个时段。", True),
    ("早上 7:10 出门。", False),
    ("晚餐改到 18:30。", False),
    ("早上 7:30，约 198.11 元。", False),
    ("未提供的 99.91.", False),
    ("时间是 30:18。", False),
])
def test_writer_handles_price_formatting_without_recombining_times(text, ok):
    assert _supported_numbers(text, "早餐 07:30，晚餐 18:10，合计 198.1 元。") is ok


def _stop_intake(client, old, **form):
    client.scope(old, coupled=True)
    client.pause_role = "entry"
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=old, **form)).session_id
    try:
        assert client.arrived.wait(10)
        assert service.cancel(sid).status == "failed"
    finally:
        client.resume.set()
    return service, sid


@pytest.mark.parametrize("old,request_text,role", [
    ("下周上夜班，正发愁怎么吃怎么练，给我整个五天的吧。",
     "快赶不上地铁了，便利店买份早饭吃。十五块以内就行，我不爱甜的，最好拿了就能走。", FOOD),
    ("明后天在外地，午饭和跑步一起安排。", "我只有十分钟，给个工位拉伸的小建议。", MOVE),
])
def test_stopped_intake_does_not_turn_next_request_into_full_replan(old, request_text, role):
    client = Team()
    service, sid = _stop_intake(client, old)
    client.scope(request_text, (role,), ask_only=role == MOVE)
    client.facts.append(_fact("constraints", [request_text], request_text))
    if role == FOOD:
        from tests.test_team_continuity import _meal
        client.nutrition = [_command("calculate_meal_or_plan", scope="single_meal",
                                     authorization_quote=request_text, meals=[_meal(DAYS[0], "breakfast")]),
                            "就这一顿早餐。"]
    child = service.follow_up_chat(sid, request_text)
    trace = service.wait(child.session_id, 12)
    state = service.store.get(child.session_id)
    assert state.follow_up.parent_session_id == sid
    assert state.entry_profile["fresh_after_stop"]
    assert trace.status == "completed" and not trace.condition_changes
    assert [a.expert_id for a in trace.artifacts] == [role]
    assert trace.profile.constraints == [request_text]
    assert "上个问题已被用户停止" in client.extracts[-1]
    assert not client.summary
    assert service.snapshot(sid).status == "failed" and not service.snapshot(sid).artifacts
    prompt = client.requests[0][1]
    assert any("上轮已由用户停止" in m["content"] and old in m["content"] for m in prompt)
    assert all("以下为上一轮已发布结果" not in m["content"] for m in prompt)
    assert prompt[-1]["content"] == request_text
    if role == FOOD:
        assert sum(len(d.meals) for d in trace.final_plan.meal_plan.daily_plans.values()) == 1


def test_stop_does_not_discard_submitted_restrictions_or_suppress_review():
    client = Team()
    service, sid = _stop_intake(client, "排一下下周。", constraints=["花生过敏"])
    text = "上午买杯豆浆可以吗？"
    client.scope(text, (FOOD,), ask_only=True)
    child = service.follow_up_chat(sid, text)
    trace = service.wait(child.session_id, 12)
    assert trace.status == "completed" and "花生过敏" in trace.profile.constraints
    assert not service.store.get(child.session_id).entry_profile.get("fresh_after_stop")
    assert RISK in {a.expert_id for a in trace.artifacts}


def test_cancel_during_composition_cannot_revive_a_stale_reply():
    client = Team()
    client.scope(FIRST)
    client.pause_role = "writer"
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(10)
        assert service.snapshot(sid).writing
        stop = service.cancel(sid)
        assert stop.status == "failed" and stop.final_plan is None
    finally:
        client.resume.set()
    assert service.get_trace(sid).events[-1].type == "error"


def test_single_expert_does_not_pay_for_duplicate_prose_or_repeat_an_answered_question():
    raw = "有时候实在想不出下班吃什么。"
    ask = dict(question="通常在哪吃？", why="能选你下班后买得到的。", options=["家里", "单位", "沿途"])
    client = Team()
    client.questions = [ask]
    client.scope(raw, (FOOD,), ask_only=True)
    client.nutrition = ["备一个能带走的搭配。"]
    service = client.service()
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    assert trace.total_token_usage.llm_calls == 2
    assert trace.final_plan.next_question == {**ask, "blocking": False}
    assert not client.summary
    text = "周一在单位，剩下几天回家。"
    client.scope(text, (FOOD,))
    client.questions = []
    second = _trace(service, service.follow_up_chat(trace.session_id, text))
    assert not hasattr(second.final_plan, "next_question")
    assert "通常在哪吃" in client.extracts[-1]


@pytest.mark.parametrize("roles", [(RISK,), (RISK, MOVE), (FOOD,)])
def test_correction_with_a_question_keeps_mandatory_review_and_only_requested_roles(roles):
    from tests.test_v2_report_corrections import urate, observation, check

    client = Team()
    service = client.service()
    ask = "帮我看一下这个项目。"
    client.scope(ask, (RISK,), safety="required", ask_only=True)
    text = "体检报告（已核对）\n" + urate(491)
    client.risk = [check(observation(0, "uric_acid", 491, "μmol/L")), "先核对报告。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=ask+"\n"+text)))
    correction = "体检报告（更正）\n" + urate(379)
    client.risk = [check(observation(0, "uric_acid", 379, "μmol/L")), "按最新结果复核。"]
    question = {RISK: "那我还需要复查吗？", MOVE: "有影响吗，打球还行吗？",
                FOOD: "帮我看晚饭怎么吃就行。"}[roles[-1]]
    client.scope(question, roles, safety="required", ask_only=True)
    client.requests.clear()
    child = _trace(service, service.follow_up_chat(first.session_id, question+"\n"+correction))
    assert [a.expert_id for a in child.artifacts] == list(dict.fromkeys([RISK, *roles]))
    assert len(client.summary) == int(roles != (RISK,))
    assert "结果 379" in str(client.requests[0]) and "结果 491" not in str(client.requests[0])


def test_correction_without_a_verifiable_risk_check_never_releases_training():
    client = Team()
    service = client.service()
    ask = "先帮我看看肌酐。"
    client.scope(ask, (RISK,), safety="required", ask_only=True)
    text = "体检报告（已核对）\n· 项目 肌酐｜日期 2026-12-15｜结果 91｜单位 μmol/L｜参考区间 53-106"
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=ask+"\n"+text)))
    correction = text.replace("已核对", "更正").replace("91", "79")
    query = "那我能不能开始训练？"
    client.scope(query, (RISK, MOVE), safety="required")
    client.requests.clear()
    child = _trace(service, service.follow_up_chat(first.session_id, query+"\n"+correction))
    assert {name for name, _ in client.requests} == {"risk"}
    assert not any(row.expert_id == MOVE for row in child.artifacts)
    assert "结果 79" in str(client.requests[0]) and "结果 91" not in str(client.requests[0])


def test_invalid_advice_and_unsupported_change_scope_are_not_treated_as_facts():
    assert question([dict(question="请打开", why="有链接", options=["https://invalid.test"])]) is None
    assert change_scope({"domains": ["safety"], "diet": "independent"}, "原话", "转述", 1) is None
    assert change_scope({"domains": ["other"], "diet": "independent"}, "原话", "原话", 1) is None
    assert budget_quote("一天最多花四十", 40, "我一天最多花四十，早午餐已经花了二十三")
    assert not budget_quote("早午餐已经花了二十三", 23, "我一天最多花四十，早午餐已经花了二十三")
    assert not budget_quote("早餐十五块", 15)


@pytest.mark.parametrize("path,raw,value", [
    ("age", "我二十三岁", 23), ("height_cm", "身高一百七十二厘米", 172),
    ("weight_kg", "体重六十公斤", 60), ("weight_kg", "重五十二点五千克", 52.5),
])
def test_verified_measurements_accept_spoken_numbers_without_changing_the_quote(path, raw, value):
    from core.profile_extract import _validated
    assert _validated(path, value, raw, raw) == value
    with pytest.raises(ValueError):
        _validated(path, value + 1, raw, raw)


@pytest.mark.parametrize("raw", ["体重六十斤", "我妈六十公斤", "体重负六十公斤", "六十分钟", "一百六十公斤"])
def test_spoken_numbers_cannot_change_subject_unit_or_magnitude(raw):
    from core.profile_extract import _validated
    with pytest.raises(ValueError):
        _validated("weight_kg", 60, raw, raw)


def _served_week(place="中午就在食堂买"):
    client = Team()
    service = client.service()
    first = FIRST + place
    client.scope(first, (FOOD,))
    client.facts.append(_fact("constraints", [place], place))
    client.nutrition = [_week(first), "餐单完成。"]
    parent = _trace(service, service.start_chat(UserHealthProfile(raw_text=first)))
    assert parent.final_plan.meal_plan
    assert [row.expert_id for row in parent.artifacts] == [FOOD]
    assert parent.profile.constraints == [place]
    client.requests.clear()
    return service, client, parent


def test_local_portion_follow_up_delivers_real_energy_delta_only_calls_one_expert():
    from tests.test_team_continuity import DAYS, _edit, _changed
    service, client, first = _served_week()
    raw = "只把第四天午餐米饭减半，少了多少千卡？"
    client.scope(raw, (FOOD,), ask_only=False)
    client.facts.append(_fact("follow_up_focus", FOOD, raw))
    client.nutrition = [_edit(raw, grams=40), "这顿少了一些。"]
    child = _trace(service, service.follow_up_chat(first.session_id, raw))
    assert {role for role, _ in client.requests} == {"nutrition"}
    assert not client.summary
    old, new = first.final_plan.meal_plan, child.final_plan.meal_plan
    assert _changed(old, new) == [(DAYS[3], 1)]
    before, after = (menu.daily_plans[DAYS[3]].meals[1].meal_kcal for menu in (old, new))
    assert f"{before-after:.2f}".rstrip("0").rstrip(".") in child.final_plan.summary_markdown
    assert "少了" in child.final_plan.summary_markdown


def test_new_safety_question_is_not_lost_in_old_food_scope():
    service, client, first = _served_week()
    raw = "家里有过敏史，这个菜我能吃吗？"
    client.scope(raw, (RISK, FOOD), safety="required", ask_only=True)
    client.facts.append(_fact("follow_up_focus", FOOD, raw))
    child = _trace(service, service.follow_up_chat(first.session_id, raw))
    assert child.dispatch_logs[0].target_expert == RISK
    assert client.requests[0][0] == "risk"


@pytest.mark.parametrize("answer", [None, "留着原菜，只把时间改到十二点半，其他天照旧。"])
def test_ambiguous_edit_waits_for_permission_or_preserves_last_publication(answer):
    service, client, first = _served_week()
    text = "那天的中饭就不用管了。"
    client.scope(text, (FOOD,))
    q = "中饭是保留原样，还是这次自己解决？"
    options = ["先留原样", "自己解决", "改成聚餐"]
    client.questions = [dict(question=q, options=options, why="免得误删已经约好的午餐。", blocking=True)]
    started = service.follow_up_chat(first.session_id, text)
    waiting = service.get_trace(started.session_id)
    assert waiting.status == "waiting_clarification"
    assert waiting.pending_clarification.questions == [q]
    assert waiting.pending_clarification.options == options
    assert not client.requests and not waiting.artifacts
    client.facts = []
    client.questions = []
    service.submit_clarification(waiting.session_id, {q:answer} if answer else None, skip=not answer)
    reply = _trace(service, waiting)
    if answer:
        assert answer in reply.condition_changes[-1].new_condition_text
        assert any(answer in str(messages) for role, messages in client.requests if role == "nutrition")
    else:
        assert not client.requests and not reply.condition_changes
        assert "先不更改" in reply.final_plan.summary_markdown
        again = _trace(service, service.follow_up_chat(reply.session_id, "看看原来那份安排。"))
        assert again.final_plan.meal_plan == first.final_plan.meal_plan
    assert service.get_trace(first.session_id) == first



def _both_plans():
    client = Team()
    service = client.service()
    client.scope(FIRST, coupled=True)
    client.nutrition = [_week(), "已核算每餐。"]
    client.fitness = [_command("commit_fitness_plan", scope="single", knee_injury=False, sessions=[
        dict(date=DAYS[0], start_time="10:00", duration_min=10, exercise="快走")],
        constraints=dict(scene="outdoor", equipment="none", intensity="low")), "已核对餐后间隔。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert first.final_plan.meal_plan and first.final_plan.exercise_and_schedule.exercise_sessions
    assert any("给团队留两三句" in str(messages) for _, messages in client.requests)
    client.requests.clear()
    client.summary.clear()
    return service, client, first


def _confirm_lunch():
    service, client, parent = _both_plans()
    raw = "中饭就算了吧。"
    client.scope(raw, (FOOD,))
    question = "午饭保留，还是和同学聚餐？"
    client.questions = [dict(question=question, options=["自己带饭", "先留原样", "一起聚餐"],
                             why="确认这顿饭是否还需安排。", blocking=True)]
    child = service.follow_up_chat(parent.session_id, raw)
    assert service.get_trace(child.session_id).status == "waiting_clarification"
    assert not client.requests
    client.questions = []
    return service, client, parent, child, raw, question


def _external(quote):
    return _command("apply_scoped_meal_revision", date=DAYS[1], meal_slot="lunch", scene="external",
                    meal_kind="external", label="在外面吃", authorization_quote=quote)


def test_clarification_free_reply_is_the_current_permission_with_training_independently_rechecked():
    service, client, parent, child, raw, question = _confirm_lunch()
    answer = "第二天中午出去吃，时间别改，吃啥多少钱都还不知道。运动不用改。"
    client.facts = [_fact("change_scope", dict(domains=["diet"], diet="review"), answer)]
    client.nutrition = [_external(answer), "只换了午餐。"]
    service.submit_clarification(child.session_id, {question: answer})
    trace = _trace(service, child)
    assert trace.condition_changes[0].new_condition_text == answer
    assert trace.profile.constraints == parent.profile.constraints
    assert question not in str([e.snippet for e in trace.evidences if e.source_type == "USER_INPUT"])
    messages = next(messages for role, messages in client.requests if role == "nutrition")
    assert messages[-3:] == [{"role": "user", "content": raw}, {"role": "assistant", "content": question},
                            {"role": "user", "content": answer}]
    assert "risk" in [role for role, _ in client.requests]
    assert "fitness" not in [role for role, _ in client.requests]
    assert not client.summary
    assert set(a.expert_id for a in trace.artifacts) == {FOOD, RISK, MOVE}
    assert _changed(parent.final_plan.meal_plan, trace.final_plan.meal_plan) == [(DAYS[1], 1)]
    after = trace.final_plan.meal_plan.daily_plans[DAYS[1]]
    lunch = after.meals[1]
    assert lunch.meal_kind == "external" and lunch.meal_kcal is None
    assert lunch.start_time == parent.final_plan.meal_plan.daily_plans[DAYS[1]].meals[1].start_time
    assert after.total_cost_rmb is None and after.budget_passed is None
    assert (trace.final_plan.exercise_and_schedule.exercise_sessions
            == parent.final_plan.exercise_and_schedule.exercise_sessions)
    assert service.get_trace(parent.session_id) == parent


@pytest.mark.parametrize("bad_source", ["original", "history", "question"])
def test_clarification_cannot_grant_a_write_from_other_sources(bad_source):
    service, client, parent, child, raw, question = _confirm_lunch()
    answer = "我还没说好呢，先留着。"
    client.facts = [_fact("change_scope", dict(domains=["diet"], diet="review"), answer)]
    quote = {"original": raw, "history": FIRST, "question": "和同学聚餐"}[bad_source]
    client.nutrition = [_external(quote), "没改。"]
    service.submit_clarification(child.session_id, {question: answer})
    trace = _trace(service, child)
    assert trace.final_plan.meal_plan == parent.final_plan.meal_plan
    assert "tool_error" in str(client.requests)


def test_clarification_with_urgent_change_cannot_use_lightweight_recheck():
    service, client, parent, child, raw, question = _confirm_lunch()
    answer = "现在突然胸口压榨样疼，还喘不过气。"
    client.facts = [_fact("change_scope", dict(domains=["diet"], diet="review"), answer)]
    service.submit_clarification(child.session_id, {question: answer})
    trace = _trace(service, child)
    assert trace.final_plan.risk_redlines and not trace.final_plan.exercise_and_schedule
    assert not client.requests


def test_unambiguous_meal_only_assignment_checks_the_old_training_without_rewriting_it():
    service, client, parent = _both_plans()
    raw = "我第二天晚饭改成五点半吧，其他不动。"
    client.scope(raw, (FOOD,))
    client.nutrition = [_command("apply_scoped_meal_revision", date=DAYS[1], meal_slot="dinner",
                                  start_time="17:30", end_time="18:00", authorization_quote=raw), "只改这一餐。"]
    trace = _trace(service, service.follow_up_chat(parent.session_id, raw))
    assert _changed(parent.final_plan.meal_plan, trace.final_plan.meal_plan) == [(DAYS[1], 2)]
    assert (trace.final_plan.exercise_and_schedule.exercise_sessions
            == parent.final_plan.exercise_and_schedule.exercise_sessions)
    assert "fitness" not in [role for role, _ in client.requests]
    assert not client.summary
    assert next(a for a in trace.artifacts if a.expert_id == MOVE).token_usage.llm_calls == 0


def test_missing_role_for_ambiguous_edit_asks_once_without_starting_three_duplicate_discussions():
    service, client, first = _both_plans()
    client.facts = []
    ask = "要保留午餐，还是由你自行安排？"
    client.questions = [dict(question=ask, options=[], why="避免改错餐次。", blocking=True)]
    pending = service.follow_up_chat(first.session_id, "明天中午就算了吧。")
    assert service.get_trace(pending.session_id).status == "waiting_clarification"
    assert not client.requests and not client.summary
    assert "10:00–10:10" in client.extracts[-1] and "12:00–12:30" in client.extracts[-1]
    assert "大米" not in client.extracts[-1]
    answer = "明天中午我自己出去吃，别的不要变。"
    client.facts = [_fact("change_scope", dict(domains=["diet"], diet="review"), answer)]
    client.nutrition = [_external(answer), "聚餐留位。"]
    service.submit_clarification(pending.session_id, {ask:answer})
    trace = _trace(service, pending)
    assert _changed(first.final_plan.meal_plan, trace.final_plan.meal_plan) == [(DAYS[1], 1)]
    assert trace.final_plan.exercise_and_schedule.exercise_sessions
    assert any(role == "risk" for role, _ in client.requests)


def test_ambiguous_edit_with_explicit_safety_concern_cannot_delay_risk_review():
    service, client, first = _both_plans()
    text = "我昨晚摔了，脚腕现在走路还疼，明天那个就算了吧。"
    client.scope(text, (RISK, MOVE), safety="required")
    client.questions = [dict(question="要取消哪一项？", why="避免删错安排。", options=[], blocking=True)]
    child = service.follow_up_chat(first.session_id, text)
    assert service.get_trace(child.session_id).status != "waiting_clarification"
    assert client.requests[0][0] == "risk"
