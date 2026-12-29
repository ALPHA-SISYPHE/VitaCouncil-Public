"""产品接待的临时日程。传输替身只提交提案，使用实际日期校验和入口回执。"""
from copy import deepcopy
from datetime import date

import pytest

from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _validated, extract_entry_profile, verify_entry_provenance
from core.schemas import UserHealthProfile
from core.session import SessionStore
from tests.test_profile_extraction import Client, default_manager, proposal, response
from tools.meal_revision import fixed_windows

TODAY = date(2026, 12, 31)
SOURCE = "明天白天在学校，11:50 到 13:30 有实验课"
REQUEST = "帮我把明天的食堂三餐和下午二十分钟平地散步排一下。"
RAW = SOURCE + "，吃好午饭还得走十分钟去教室。" + REQUEST + "午餐放在课前，一天不超过四十块，其他天先不排。"
SLOT = dict(start_time="11:50", end_time="13:30", label="实验课", is_fixed=True)


def joint(text, **overrides):
    return proposal("team_scope", dict(roles=["nutritionist", "fitness_schedule"], safety="screened",
                                       coupled=True, ask_only=False) | overrides, text)


def missed(raw=RAW):
    return [joint(raw), proposal("constraints", ["明天白天在学校", "11:50 到 13:30 有实验课"], raw),
            proposal("plan_window", "tomorrow", REQUEST), proposal("daily_budget_rmb", 40, "一天不超过四十块")]


def read(raw, facts, *replies, today=TODAY, course=False, supplied=None):
    profile = UserHealthProfile(raw_text=raw, **(supplied or {}))
    state = SessionStore().create(profile, mode="dynamic", use_memory=False, today=today, eval_mode=course)
    state.entry_profile.update(coordinator=True, interactive=True)
    client = Client(response(facts), *[r if isinstance(r, Exception) else response(r) for r in replies])
    model = default_manager(client, retries=2)
    assert extract_entry_profile(state.profile_manager, model_manager=model, state=state,
                                 resolve_team=True, review_schedule=not course, resolve_calendar=True)
    assert model.max_retries == 2
    return state, client


@pytest.mark.parametrize("word,anchor,iso,dow", [
    ("今天", "2026-12-31", "2026-12-31", "Thu"), ("今日", "2026-12-31", "2026-12-31", "Thu"),
    ("明天", "2026-12-31", "2027-01-01", "Fri"), ("明日", "2028-02-28", "2028-02-29", "Tue"),
    ("后天", "2026-12-26", "2026-12-28", "Mon"), ("后日", "2028-02-28", "2028-03-01", "Wed"),
])
def test_calendar_rollover_survives_reload_without_recurring(word, anchor, iso, dow):
    text = word + "下午两点到四点半答辩"
    slot = dict(start_time="14:00", end_time="16:30", label="答辩", is_fixed=True)
    state, model = read(text, [joint(text), proposal("fixed_schedule", [slot], text)],
                        today=date.fromisoformat(anchor))
    assert len(model.calls) == 1
    reloaded = decode_turn(encode_turn(state)).profile
    event, = reloaded.fixed_schedule
    assert (event.date, event.day_of_week, event.label, event.is_fixed) == (iso, dow, "答辩", True)
    proof = verify_entry_provenance(reloaded)
    assert proof["accepted_paths"] == ["fixed_schedule"]
    assert proof["paths"]["fixed_schedule"]["calendar_anchor"] == anchor
    assert fixed_windows(reloaded, iso)[0]
    assert fixed_windows(reloaded, date.fromordinal(date.fromisoformat(iso).toordinal() + 7).isoformat()) == [None]


@pytest.mark.parametrize("slot", [SLOT, dict(SLOT, date="明天"), dict(SLOT, day_of_week="Fri"),
                                  dict(SLOT, day_of_week="Fri", date="2027-01-01")])
def test_event_grounded_before_or_after_calendar_proposal(slot):
    proposal_row = proposal("fixed_schedule", slot, SOURCE)
    for facts in ([proposal_row, *missed()], [*missed(), proposal_row]):
        state, client = read(RAW, facts)
        assert len(client.calls) == 1
        assert state.profile.fixed_schedule[0].date == state.profile.plan_start_date == "2027-01-01"
        assert "fixed_schedule" in verify_entry_provenance(state.profile)["accepted_paths"]
        event, = [e for e in state.evidences if e.evidence_id.endswith("fixed_schedule")]
        assert event.snippet == SOURCE and event.source_ref == "profile.raw_text"


def test_calendar_anchor_remains_session_day_even_with_explicit_future_plan():
    text = "后天我值班，从 18:00 到 20:00"
    slot = dict(start_time="18:00", end_time="20:00", label="值班", is_fixed=True)
    state, client = read(text, [joint(text), proposal("fixed_schedule", [slot], text)],
                         supplied={"plan_start_date": "2027-02-01"})
    assert len(client.calls) == 1
    assert state.profile.plan_start_date == "2027-02-01"
    assert state.profile.fixed_schedule[0].date == "2027-01-02"


@pytest.mark.parametrize("text,label", [
    ("我明天 11:50 到 13:30 有一节实验课", "实验课"), ("本人明日 11:50–13:30 要参加例会", "例会"),
    ("明天我有课，从 11:50 到 13:30", "课"), ("明天 11:50 到 13:30 在学校值班", "值班"),
    ("明天 11:50 到 13:30 有实验课。午餐放在上课之前。", "实验课"),
])
def test_original_subject_and_event_are_retained(text, label):
    value, = _validated("fixed_schedule", [dict(SLOT, label=label)], text, text, schedule_today=TODAY)
    assert value["date"] == "2027-01-01" and value["label"] == label


@pytest.mark.parametrize("anchor,weekday,iso", [("每周二", "Tue", None), ("2027-01-06", "Wed", "2027-01-06")])
def test_a_later_relative_request_does_not_replace_a_weekday_or_absolute_date(anchor, weekday, iso):
    event = anchor + " 11:50 到 13:30 有实验课"
    text = event + "，请排明天的三餐。"
    slot = dict(SLOT, day_of_week=weekday, date=iso)
    for quote in (event, text):
        state, client = read(text, [joint(text), proposal("fixed_schedule", [slot], quote)])
        assert len(client.calls) == 1
        assert state.profile.fixed_schedule[0].date == iso
        assert "calendar_anchor" not in verify_entry_provenance(state.profile)["paths"]["fixed_schedule"]


@pytest.mark.parametrize("edit", ["anchor", "calendar", "proof", "date", "raw", "label", "times", "lost"])
def test_provenance_is_rechecked_not_recovered_from_status_alone(edit):
    state, _ = read(RAW, [*missed(), proposal("fixed_schedule", [SLOT], SOURCE)])
    current = deepcopy(state.profile)
    proof = current.entry_provenance
    row, = [s for s in proof["fields"] if s["path"] == "fixed_schedule"]
    evidence = current.entry_evidence[row["evidence_id"]]
    if edit == "anchor":
        row["calendar_anchor"] = "2026-12-30"
    elif edit == "calendar":
        proof["calendar"]["anchor"] = "2026-12-30"
    elif edit == "proof":
        evidence["calendar_anchor"] = "2027-01-01"
    elif edit == "raw":
        current.raw_text = "室友说，" + current.raw_text
    elif edit == "lost":
        row.pop("calendar_anchor")
        evidence.pop("calendar_anchor")
    else:
        key, value = {"date": ("date", "2027-01-08"), "label": ("label", "上学"),
                      "times": ("start_time", "11:00")}[edit]
        setattr(current.fixed_schedule[0], key, value)
        row["value"][0][key] = evidence["value"][0][key] = value
    assert "fixed_schedule" not in verify_entry_provenance(current)["accepted_paths"]


@pytest.mark.parametrize("text,label", [
    ("我同事明天 11:50 到 13:30 有实验课", "实验课"), ("他明天 11:50 到 13:30 有实验课", "实验课"),
    ("我哥明天 11:50 到 13:30 有实验课", "实验课"), ("同学说，明天 11:50 到 13:30 有实验课", "实验课"),
    ("明天 11:50 到 13:30 没有实验课", "实验课"), ("明天 11:50 到 13:30 的实验课取消了", "实验课"),
    ("昨天说，明天 11:50 到 13:30 有实验课", "实验课"), ("如果明天 11:50 到 13:30 有实验课", "实验课"),
    ("明天 11:50 到 13:30 有实验课吗", "实验课"), ("明天 11:50 到 13:30 有实验课？", "实验课"),
    ("明天 11:50 到 13:30 有实验课，后来说取消了", "实验课"), ("大后天 11:50 到 13:30 有实验课", "实验课"),
    ("明天或者后天 11:50 到 13:30 有实验课", "实验课"), ("明天和后天 11:50 到 13:30 有实验课", "实验课"),
    ("从明天开始每天 11:50 到 13:30 有实验课", "实验课"), ("明天 11:50 到 13:30 可用", "可用"),
    ("明天 11:50 到 13:30 我有空", "有空"), ("明天 11:50 到 13:30 能跑步", "跑步"),
    ("明天 11:50 到 13:30 训练", "训练"), ("明天安排午餐 11:50 到 13:30", "午餐"),
    ("明天 11:50 到 13:30 可以去听讲座", "讲座"), ("明天 11:50 到 13:30 先吃饭", "吃饭"),
    ("明天白天在学校，11:50 到 13:30 有实验课", "学校"), ("明天 11:50 开始，13:30 有实验课", "实验课"),
    ("明天 11:50 到 13:30 有实验课，14:30 还有课", "实验课"), ("明天 11:50 到 13:30 有实验课", "明天"),
    ("小陈明天 11:50 到 13:30 有实验课", "实验课"), ("明天小陈 11:50 到 13:30 有实验课", "实验课"),
    ("明天 11:50 到 13:30 小陈有实验课", "实验课"), ("明天 11:50 到 13:30 有实验课。通知改期。", "实验课"),
    ("明天 11:50 到 13:30 有时间", "时间"), ("明天 11:50 到 13:30 能游泳", "游泳"),
    ("明天 11:50 到 13:30 有实验课", "有"), ("明天 11:50 到 13:30 我有实验课", "我"),
    ("明天 11:50 到 13:30 是可自由支配的时间", "自由支配"), ("明天在学校，11:50 到 13:30", "学校"),
    ("明天 11:50 到 13:30 有实验课。后来我不去了。", "实验课"), ("明天 11:50 到 13:30 可游泳", "游泳"),
    ("明天 11:50 到 13:30 在学校值班", "学校"), ("明天 11:50 到 13:30 有实验课", "实验"),
    ("明天 11:50 到 13:30 王老师开会", "开会"), ("明天 11:50 到 13:30 可练球", "练球"),
])
def test_unbound_reference_does_not_authorize_an_event(text, label):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [dict(SLOT, label=label)], text, text, schedule_today=TODAY)


@pytest.mark.parametrize("quoted,raw", [
    ("11:50 到 13:30 有实验课", SOURCE), (SOURCE, "上次说过，" + SOURCE),
    (SOURCE, "室友说。" + SOURCE), (SOURCE, SOURCE + "，不过取消了"),
    (SOURCE, "不是我，" + SOURCE), (SOURCE, SOURCE + "还是没有？"), (SOURCE, SOURCE + "。又说" + SOURCE),
    ("明天 11:50 到 13:30 有实验课", "听说他明天 11:50 到 13:30 有实验课"),
])
def test_a_substring_cannot_hide_the_owner_negation_or_question(quoted, raw):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [SLOT], quoted, raw, schedule_today=TODAY)


@pytest.mark.parametrize("override", [dict(start_time="11:51"), dict(end_time="13:31"), dict(date="2027-01-08"),
                                      dict(day_of_week="Mon"),dict(end_day_of_week="Sat"),dict(label="实验室"),
                                      dict(is_fixed=False),dict(label="13:30"),dict(role="self")])
def test_correction_cannot_authorize_unproved_fields(override):
    wrong = proposal("fixed_schedule", [dict(SLOT, **override)], SOURCE)
    state, client = read(RAW, [*missed(), wrong], [wrong])
    assert len(client.calls) == 2 and not state.profile.fixed_schedule
    assert state.entry_profile["schedule_review_pending"]
    assert state.profile.entry_provenance["schedule_review_pending"]


@pytest.mark.parametrize("intro,join", [
    ("昨天的电影取消了", "。"), ("我同学推荐这家食堂", "，"), ("过去的健身计划作废了", ""),
])
@pytest.mark.parametrize("separate", [True, False])
def test_event_evidence_survives_independent_background_and_reopen(intro, join, separate):
    event = "明天11:50至13:30有实验课"
    request = "帮我把明天的午餐排在课前。食堂十一点开"
    raw = intro + join + event + "，" + request
    parts = (dict(request=request, other=intro + join + event) if separate
             else dict(request=event + "，" + request, other=[intro]))
    facts = [joint(raw), proposal("period_source", parts, parts["request"]),
             proposal("plan_window", "tomorrow", request), proposal("fixed_schedule", SLOT, event)]
    state, client = read(raw, facts)
    assert len(client.calls) == 1 and not state.entry_profile.get("schedule_review_pending")
    saved = decode_turn(encode_turn(state)).profile
    slot, = saved.fixed_schedule
    assert slot.date == saved.plan_start_date == "2027-01-01"
    assert verify_entry_provenance(saved)["accepted_paths"] == ["fixed_schedule"]
    saved.raw_text += "实验课取消了"
    assert not verify_entry_provenance(saved)["accepted_paths"]


@pytest.mark.parametrize("separator", ["，", "。", ""])
def test_event_anchor_does_not_depend_on_which_task_includes_other_cancellations(separator):
    event = "明天11:50至13:30有轮值"
    order = "帮我把明天午餐放在轮值前"
    extra = "。餐厅十一点开。原来的训练计划作废了。"
    raw = event + separator + order + extra
    for parts in (dict(request=raw), dict(request=order, other=[event, extra])):
        facts = [joint(raw), proposal("period_source", parts, raw),
                 proposal("plan_window", "tomorrow", order),
                 proposal("fixed_schedule", dict(SLOT, label="轮值"), event)]
        state, client = read(raw, facts, [dict(path="effective_orders", value=["nutritionist"])])
        assert not state.entry_profile.get("schedule_review_pending")
        saved = decode_turn(encode_turn(state)).profile
        assert verify_entry_provenance(saved)["accepted_paths"] == ["fixed_schedule"]
        assert saved.fixed_schedule[0].date == saved.plan_start_date == "2027-01-01"
        assert len(client.calls) == 2 and "11:50" in client.calls[-1][0]["content"]


@pytest.mark.parametrize("before,after", [("室友说，", ""), ("", "取消了"), ("", "？")])
def test_event_source_cannot_strip_subject_or_retraction(before, after):
    from core.profile_extract import _TaskSource
    event = "明天11:50至13:30有轮值"
    raw = before + event + after
    source = _TaskSource.model_validate(dict(request=event, other=[before or after]), context=raw)
    with pytest.raises(ValueError):
        _validated("fixed_schedule", dict(SLOT, label="轮值"), event, raw,
                   schedule_today=TODAY, source=source)


def test_missing_structure_corrected_by_model_once_keeps_other_facts():
    state, client = read(RAW, missed(), [proposal("fixed_schedule", [SLOT], SOURCE),
                         proposal("daily_budget_rmb", 1, "一天不超过四十块"), joint("其他天先不排", ask_only=True)])
    assert len(client.calls) == 2 and "只更正 fixed_schedule" in client.calls[1][0]["content"]
    assert client.calls[1][-1]["content"] == RAW
    assert state.profile.daily_budget_rmb == 40 and state.entry_profile["team_scope"]["ask_only"] is False
    assert state.profile.fixed_schedule[0].date == "2027-01-01"
    assert not state.entry_profile.get("schedule_review_pending")


@pytest.mark.parametrize("correction", [[], TimeoutError(), [proposal("fixed_schedule", [SLOT], SOURCE, .4)],
                                        [proposal("fixed_schedule", [SLOT], "11:50 到 13:30 有实验课")]])
def test_no_event_from_text_if_model_cannot_confirm(correction):
    state, client = read(RAW, missed(), correction)
    assert len(client.calls) == 2
    assert not state.profile.fixed_schedule and state.entry_profile["schedule_review_pending"]


def test_omission_cannot_be_filled_with_a_different_sentence_at_the_same_time():
    other = "后天 11:50 到 13:30 有实验课"
    text = RAW + other
    facts = missed()
    facts[1] = proposal("constraints", [SOURCE], SOURCE)
    state, client = read(text, facts, [proposal("fixed_schedule", [SLOT], other)])
    assert len(client.calls) == 2 and state.entry_profile["schedule_review_pending"]
    assert not state.profile.fixed_schedule


def test_low_confidence_for_an_already_registered_constraint_stays_pending_without_retry():
    state, client = read(RAW, [*missed(), proposal("fixed_schedule", [SLOT], SOURCE, .6)])
    assert len(client.calls) == 1 and state.entry_profile["schedule_review_pending"]
    assert not state.profile.fixed_schedule


def test_model_constraints_cannot_displace_the_supplied_form_to_trigger_a_retry():
    state, client = read(RAW, missed(), supplied={"constraints": ["手填限制"]})
    assert len(client.calls) == 1 and not state.profile.fixed_schedule
    assert not state.entry_profile.get("schedule_review_pending")
    assert state.profile.constraints == ["手填限制"]


def test_missing_fixed_flag_cannot_turn_a_relative_time_into_an_appointment():
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [{k: v for k, v in SLOT.items() if k != "is_fixed"}],
                   SOURCE, RAW, schedule_today=TODAY)


@pytest.mark.parametrize("mode", ["low","no_constraint", "only_clock", "one_role", "advice", "uncoupled",
                                  "ambiguous", "mentioned", "form", "course", "availability"])
def test_only_coupled_high_confidence_registered_constraints_can_reopen_extraction(mode):
    raw, facts = RAW, missed()
    if mode == "low":
        facts[1]["confidence"] = .7
    if mode == "no_constraint":
        facts.pop(1)
    if mode == "only_clock":
        facts[1]["value"] = ["11:50 到 13:30"]
    if mode == "one_role":
        facts[0]["value"]["roles"] = ["fitness_schedule"]
    if mode == "advice":
        facts[0]["value"]["ask_only"] = True
    if mode == "uncoupled":
        facts[0]["value"]["coupled"] = False
    if mode == "ambiguous":
        raw = "也许" + RAW
    if mode == "mentioned":
        raw = "室友说，" + RAW
    if mode == "availability":
        raw = "明天 11:50 到 13:30 可以散步。请排一天三餐和散步。"
        facts = [joint(raw), proposal("constraints", ["11:50 到 13:30 可以散步"], raw)]
    state, client = read(raw, facts, course=mode=="course", supplied={"fixed_schedule": []} if mode=="form" else None)
    assert len(client.calls) == 1 and not state.profile.fixed_schedule
    assert not state.entry_profile.get("schedule_review_pending")


def test_receipt_repair_and_score_repair_share_the_one_retry():
    malformed = missed()
    del malformed[-1]["confidence"]
    for first, second in (([], missed()), (malformed, [missed()[-1]]), ([], malformed)):
        state, client = read(RAW, first, second)
        assert len(client.calls) == 2 and not state.profile.fixed_schedule
        assert state.entry_profile["schedule_review_pending"]


def test_condition_update_uses_supplied_session_clock_without_changing_the_period():
    from core.profile import ProfileManager
    manager = ProfileManager.start(UserHealthProfile(raw_text=SOURCE), today=TODAY)
    client = Client(response([joint(SOURCE), proposal("fixed_schedule", [SLOT], SOURCE)]))
    model = default_manager(client)
    assert extract_entry_profile(manager, model_manager=model, ledger=model.bind("test"),
                                 condition_update=True, resolve_team=True, review_schedule=True)
    assert len(client.calls) == 1
    assert manager.profile.fixed_schedule[0].date == "2027-01-01"
    assert manager.profile.plan_start_date == TODAY.isoformat()
    assert verify_entry_provenance(manager.profile)["accepted_paths"] == ["fixed_schedule"]


@pytest.mark.parametrize("repair", [False, True])
def test_joint_delivery_only_checks_food_close_to_verified_once_event(repair):
    from tests.test_coordinator import Remote, FOOD, MOVE, _scope, _receipt
    from tests.test_team_continuity import _walk
    from tests.test_v2_meal_period import command, rotation
    source = "明天 13:10–14:00 有例会"
    request = "请给我排明天一天的食堂三餐和上午快走。"
    raw = source + "。" + request
    event = proposal("fixed_schedule", [dict(start_time="13:10", end_time="14:00",
                                               label="例会", is_fixed=True)], source)

    class Reception(Remote):
        def complete(self, messages, *, timeout):
            if "只更正 fixed_schedule" in messages[0]["content"]:
                self.facts = [event]
            return super().complete(messages, timeout=timeout)

    client = Reception()
    service = client.service()
    service._clock = lambda: TODAY
    client.facts = [_scope(request, FOOD, MOVE, ask_only=False, coupled=True),
                    proposal("plan_window", "tomorrow", request), proposal("plan_duration", 1, request),
                    proposal("constraints", [source], source) if repair else event]
    args = command(authorization_quote=request, rotation=[rotation(s, scene="canteen")
                   for s in ("breakfast", "lunch", "dinner")])
    client.roles[FOOD] = [dict(tool="calculate_meal_or_plan", arguments=args), "三餐已核算。"]
    client.roles[MOVE] = [_walk("2027-01-01"), "上午可以快走。"]
    client.replies = [_receipt("可以到餐单里查看三餐，上午快走。", 3, 1)]
    trace = client.begin(service, raw)
    assert client.order.count("entry") == 1 + repair
    assert client.order.index(FOOD) < client.order.index(MOVE) < client.order.index("writer")
    assert trace.total_token_usage.llm_calls == len(client.order)
    assert trace.profile.fixed_schedule[0].date == trace.profile.plan_start_date == "2027-01-01"
    assert trace.profile.plan_days == 1
    assert trace.final_plan.exercise_and_schedule and trace.final_plan.meal_plan
    check, = trace.final_plan.canteen_checks
    assert check["date"] == "2027-01-01" and check["meal_slot"] == "lunch"
    assert trace.final_plan.summary_markdown.count("问过食堂") == 1
    restored = decode_turn(encode_turn(service.store.get(trace.session_id)))
    assert restored.final_plan.canteen_checks == [check]
    assert "fixed_schedule" in verify_entry_provenance(restored.profile)["accepted_paths"]
