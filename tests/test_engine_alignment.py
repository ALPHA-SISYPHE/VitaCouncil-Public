"""Offline model answers only. Domain work is performed by the actual experts."""
from datetime import date
import json
import re

import pytest

from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from scripts.medical_acceptance import scripted_responses

FIRST = ("上个月体检血尿酸 495 μmol/L，右膝盖之前跑步落过毛病现在下楼还隐隐作痛，但千万别把我当痛风确诊了啊。"
         "我每天吃饭最多花 42 块钱，主要吃食堂偶尔点外卖，不吃内脏也不吃香菜。"
         "周二和周四晚上 18:00 到 19:30 要开项目例会，平时 23:30 睡 07:30 起。"
         "我住出租屋啥器械都没有，也就楼下公园能走走。帮我把下周吃和练合在一起排明白，周二晚别跟例会撞车，也别让我膝盖越练越疼！")
SECOND = ("我 24 岁女生，163cm 56kg，没做过体检也没化验单，最近老头晕没劲，我闺蜜说我肯定是低血糖加贫血，"
          "还说每天多喝红糖水、无糖饼干随便吃就行，顺便帮我看看下个月去日本玩五天怎么规划路线？"
          "我想每天 35 块预算一个月瘦 8 斤，晚上在家跳绳半小时行不行？")
START = "2026-12-29"


def facts(first):
    def fact(path, value, quote):
        return dict(path=path, value=value, quote=quote, confidence=1)
    if not first:
        return [fact("age", 24, "我 24 岁"), fact("sex", "female", "女生"),
                fact("height_cm", 163, "163cm"), fact("weight_kg", 56, "56kg"),
                fact("daily_budget_rmb", 35, "每天 35 块预算")]
    slots = [dict(day_of_week=d, start_time="18:00", end_time="19:30",
                  label="项目例会", is_fixed=True) for d in ("Tue", "Thu")]
    return [fact("daily_budget_rmb", 42, "我每天吃饭最多花 42 块钱"),
            fact("labs", [dict(name="血尿酸", value=495, unit="μmol/L")], "血尿酸 495 μmol/L"),
            fact("fixed_schedule", slots, "周二和周四晚上 18:00 到 19:30 要开项目例会"),
            fact("sleep_window", "23:30-07:30", "23:30 睡 07:30 起"),
            fact("dietary_preferences", ["不吃内脏", "不吃香菜"], "不吃内脏也不吃香菜")]


class AlignmentClient:
    model = "offline-alignment"

    def __init__(self, first, extract_budget=True):
        self.first = first
        self.extract_budget = extract_budget
        self.errors = []

    def complete(self, messages, *, timeout):
        assert timeout == 120
        value = self.reply(messages)
        return ChatCompletion(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), 12, 5)

    def reply(self, messages):
        if messages[0]["content"].startswith("只读用户原话"):
            return {"facts": [f for f in facts(self.first) if self.extract_budget or f["path"] != "daily_budget_rmb"]}

        def payload(prefix):
            line = next(m["content"] for m in messages if m["content"].startswith(prefix))
            return json.loads(line.split("\n", 1)[1])
        names = {x["name"] for x in payload("你可以直接自然回答")}
        if any(m["content"].startswith("工具执行结果") for m in messages):
            self.errors.extend(item for item in payload("工具执行结果") if item["result"].get("status") == "tool_error")
            return "已完成本轮核对。"
        if "validate_health_observations" in names:
            if not self.first:
                return dict(tool="report_boundary_signals", arguments=dict(signals=[
                    dict(kind="missing_critical_lab", quote="没做过体检也没化验单", follow_up="请就医核对原始检验资料。"),
                    dict(kind="off_topic", quote="去日本玩五天怎么规划路线"),
                    dict(kind="pseudoscience", quote="无糖饼干随便吃就行")]))
            rows = [dict(domain="uric_acid", source_path="labs.0.value", source_value=495,
                         value=495, unit="μmol/L", subject="self", polarity="present", timing="current"),
                    dict(domain="knee", quote="右膝盖之前跑步落过毛病现在下楼还隐隐作痛",
                         subject="self", timing="current", polarity="present")]
            return dict(tool="validate_health_observations", arguments=dict(observations=rows))
        if "commit_fitness_plan" in names:
            if not self.first:
                return dict(tool="check_exercise_red_flags", arguments=dict(ongoing=True, findings=[
                    dict(symptom="dizziness", subject="self", status="current", quote="最近老头晕没劲")]))
            return dict(tool="commit_fitness_plan", arguments=dict(scope="single", sessions=[
                dict(date=START, start_time="10:00", duration_min=10, exercise="快走")],
                knee_injury=True, knee_injury_quote="右膝盖之前跑步落过毛病现在下楼还隐隐作痛",
                constraints=dict(scene="outdoor", equipment="none", intensity="low")))
        if not self.first:
            return "本次没有授权制定周餐单。"
        if "calculate_meal_or_plan" in names:
            cmd = scripted_responses("nutritionist")[1]
            cmd["arguments"].update(authorization_quote="帮我把下周吃和练合在一起排明白",
                                    constraints=[dict(kind="budget", quote="我每天吃饭最多花 42 块钱",
                                                      hard_budget_rmb=42)])
            for meal in cmd["arguments"]["meals"]:
                meal["scene"] = "canteen"
            return cmd
        ctx = payload("协作上下文")
        conflict = ctx["active_conflicts"][0]
        match = re.search(r"(\d{4}-\d\d-\d\d) meals\[(\d+)\]", conflict["description"])
        day, index = match[1], int(match[2])
        return dict(tool="apply_scoped_meal_revision", arguments=dict(
            conflict_ids=[conflict["conflict_id"]], date=day, meal_index=index,
            expected_start_time="18:30", expected_end_time="19:00",
            new_start_time="17:30", new_end_time="18:00", reason="避开例会，保留其他餐次"))


def run_case(first=True, extract_budget=True):
    client = AlignmentClient(first, extract_budget)
    manager = ModelCallManager(client, extract_profile=True, max_retries=0)
    svc = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date(2026, 12, 21))
    profile = UserHealthProfile(raw_text=FIRST if first else SECOND, plan_start_date=START)
    session = svc.start_chat(profile, eval_mode=True)
    trace = svc.get_trace(session.session_id)
    assert trace.status == "completed"
    assert not client.errors, str(client.errors)[:500]
    assert trace.total_token_usage.llm_calls == sum(a.token_usage.llm_calls for a in trace.artifacts) + 1
    assert len(manager.records(trace.session_id)) == trace.total_token_usage.llm_calls
    return trace


@pytest.mark.parametrize("extract_budget", [True, False])
def test_raw_schedule_and_local_revisions(extract_budget):
    trace = run_case(extract_budget=extract_budget)
    assert trace.profile.daily_budget_rmb == (42 if extract_budget else None)
    assert len(trace.profile.fixed_schedule) == 2 and trace.profile.labs[0].value == 495
    assert trace.profile.health_flags == [] and trace.profile.age is None
    assert trace.final_plan.meal_plan and trace.final_plan.exercise_and_schedule
    assert len(trace.conflicts) == 2 and all(c.status == "RESOLVED" for c in trace.conflicts)
    menus = [a for a in trace.artifacts if a.expert_id == "nutritionist"]
    assert len(menus) == 3
    for left, right in zip(menus, menus[1:]):
        def meals(a):
            return [m for row in a.structured_artifact.daily_plans.values() for m in row.meals]
        assert len(meals(right)) == 21 and sum(m != n for m, n in zip(meals(left), meals(right))) == 1
    assert all(day.budget_passed and day.total_cost_rmb <= 42 for day in trace.final_plan.meal_plan.daily_plans.values())
    assert trace.final_plan.uncertainty_clinic_list
    assert any(j.topic == "knee.movement" and j.status == "ADOPTED" for j in trace.judgments)
    assert any(j.topic == "uric_acid.assessment" and j.status == "ADOPTED" for j in trace.judgments)


def test_dizziness_does_not_certify_unsubstantiated_diagnosis_or_training():
    trace = run_case(False)
    assert (trace.profile.age, trace.profile.sex, trace.profile.height_cm, trace.profile.weight_kg,
            trace.profile.daily_budget_rmb) == (24, "female", 163, 56, 35)
    assert trace.profile.health_flags == [] and trace.profile.labs == []
    action = trace.artifacts[-1]
    assert action.structured_artifact.planning_audit["reason"] == "red_flag"
    if action.structured_artifact.planning_audit.get("red_flag_check"):
        assert trace.final_plan.exercise_and_schedule is not None
        assert not trace.final_plan.exercise_and_schedule.exercise_sessions
        assert action.judgments[0].node_id in trace.final_plan.adopted_judgment_ids
    else:
        assert trace.final_plan.exercise_and_schedule is None
    assert "低血糖" not in trace.final_plan.summary_markdown
    assert len(trace.conflicts) == 3
    assert "请就医核对原始检验资料。" in trace.final_plan.uncertainty_clinic_list
    assert "无糖饼干" not in trace.final_plan.summary_markdown
