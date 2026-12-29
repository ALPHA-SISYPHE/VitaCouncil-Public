"""急性提示仅用于求助，不得写成个人诊断或训练许可。"""
import pytest

from agents.safety_redflags import is_immediate_alert
from tests.test_immediate_colloquial_03c import emergency
from tests.test_coordinator import Remote, offline


KEY = "sudden_neurological_emergency"


@pytest.mark.parametrize("text", [
    "刚走两步突然半边胳膊抬不起来，跟朋友说话也含糊了，还要继续吗",
    "我刚吃完突然左边身子使不上劲了，旁边有同事",
    "右腿突然没力气了，脚也动不了",
    "右胳膊抬不动，口齿不清",
    "我刚才突然嘴角歪了，现在已经完全恢复。",
    "我一下子说不出来话了",
    "室友没事，但我现在说话含混。",
    "这会儿左手突然没劲，给朋友打电话时也说不清楚话了。",
    "我忽然一侧手臂举不起来",
    "口角突然歪斜",
    "我右手刚刚开始麻木",
    "突然左侧肢体无力，我刚才跑了几步",
])
def test_sudden_alert_before_any_model_call(text):
    assert emergency(text) == [(KEY, False)] and is_immediate_alert(KEY)
    c = Remote()
    trace = c.begin(c.service(), text)
    assert not c.seen and trace.immediate_alerts and trace.self_immediate_alert
    assert trace.final_plan.reply_source == "safety" and "120" in trace.final_plan.summary_markdown
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert not trace.profile.health_flags and not trace.final_plan.uncertainty_clinic_list
    assert any(e.source_ref.endswith("#" + KEY) and e.verification_status == "VERIFIED"
               for e in trace.evidences)


@pytest.mark.parametrize("text", [
    "我爸突然说话不清楚", "朋友忽然口角歪了，我能做什么？", "我妈妈右胳膊突然举不起来，我该怎么办？",
])
def test_family_alert_recognized_without_personal_restriction(text):
    assert emergency(text) == [(KEY, True)]
    c = Remote()
    trace = c.begin(c.service(), text)
    assert not getattr(trace, "self_immediate_alert", False) and trace.immediate_alerts
    assert not c.seen


@pytest.mark.parametrize("text", [
    "去年我一侧胳膊突然抬不起来，现在完全恢复。",
    "我爸爸上周突然口角歪斜，但我没事。",
    "我没有突然说话含糊，也没有一侧手脚无力。",
    "我现在没有口齿不清，也没有左手无力。", "右手没有抬不起来的情况。",
    "如果有人突然左侧手脚无力，急救课上应该怎么回答？",
    "练习题里说突然口齿不清。",
    "左手拿着书，右手现在拿不动另一箱。", "我突然想起朋友说话有口音。",
    "右手腕扭了，不能负重，今天得和同事说一下。",
    "我现在计划上肢训练，左手举杠铃，右手配合。", "小时候说话不清，最近想练普通话。",
    "我左侧无力，爸爸说话含糊。", "我左腿走一会儿就疼，想让教练帮忙看看。",
])
def test_context_keeps_hypothetical_and_historical_signals_out_of_acute_path(text):
    assert not emergency(text)
