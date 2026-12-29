"""本轮补充以本人新原话触发即时提示。测试从未访问远程推理服务。"""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agents.safety_redflags import resolve_safety_alerts, safety_alerts
from api.main import create_app
from tests.test_coordinator import Remote, _talk, offline


def emergency(raw):
    return [(r["rule_id"], text.startswith("你提到的家人或他人"))
            for text, r in resolve_safety_alerts(safety_alerts(raw)).items()]


@pytest.mark.parametrize("raw", [
    "我现在胸口压着疼，气也喘不上来，旁边有同事",
    "我胸闷，气儿都喘不过来了。",
    "爸妈没事，但我心口疼，气怎么也吸不进来。",
    "我以前胸口疼，现在又胸口疼还喘不上气。",
    "我胸前像被勒住了，连一口气都透不上来",
    "我胸闷，喘不过来气",
    "胸口好疼，气也一直接不上来",
    "现在胸部闷得慌，吸不进气",
])
def test_current_distress_and_associated_chest_symptoms(raw):
    assert emergency(raw) == [("chest_emergency", False), ("airway_emergency", False)]


@pytest.mark.parametrize("raw", ["我没喘不过气，也没有胸痛。", "我没有气喘不上来的感觉。",
                                 "我爸去年气儿都透不上来，已经完全恢复。",
                                 "我去年胸闷，气也接不上来。", "我没胸痛，一直呼吸正常。",
                                 "我现在没有一口气都喘不上来的感觉。", "我昨天太忙，今天终于能喘口气了。"])
def test_no_inversion_of_denied_or_past_events(raw):
    assert not emergency(raw)


@pytest.mark.parametrize("raw", ["我爸现在气喘不上来，我能帮他做什么？",
                                 "我朋友气都透不过来，我没事。",
                                 "我没有胸闷，不过我妈妈气换不上来。"])
def test_caregiver_not_patient(raw):
    assert emergency(raw) == [("airway_emergency", True)]


@pytest.mark.parametrize("prior", [False, True])
def test_ack_before_worker_runs_and_no_contradictory_tail(tmp_path, prior):
    remote = Remote()
    service = remote.service()
    headers = {"X-Vita-Workspace": str(uuid4()), "X-Vita-Conversation": "synthetic-safety"}
    raw = "我胸口闷，气怎么也喘不上来了，旁边有同事。"
    with TestClient(create_app(service, data_dir=tmp_path), headers=headers) as browser:
        if prior:
            remote.facts = [_talk("有人吗", "我在。")]
            start = browser.post("/api/chat/start", json={"profile": {"raw_text": "有人吗"}}).json()
            assert "immediate_alerts" not in start
            path, body = f"/api/chat/{start['session_id']}/follow-up", {"text": raw}
        else:
            path, body = "/api/chat/start", {"profile": {"raw_text": raw}}
        remote.seen.clear()
        tasks = []
        service.runner = type("Queue", (), {"submit": staticmethod(tasks.append)})()
        ack = browser.post(path, json=body).json()
        assert len(tasks) == 1 and ack["immediate_alerts"] and ack["self_immediate_alert"] and not remote.seen
        url = f"/api/chat/{ack['session_id']}/snapshot"
        running = browser.get(url).json()
        assert not running["events"] and running["safety_interrupted"] and running["self_immediate_alert"]
        tasks.pop()()
        final = browser.get(url).json()
        plan = final["final_plan"]
        assert ack["immediate_alerts"] == plan["risk_redlines"] and "立即" in plan["summary_markdown"]
        assert "核对原始" not in plan["summary_markdown"] and not plan["uncertainty_clinic_list"]
        assert not plan["exercise_and_schedule"] and not plan["meal_plan"] and not remote.seen


def test_family_alert_does_not_suspend_the_personal_record(tmp_path):
    remote = Remote()
    with TestClient(create_app(remote.service(), data_dir=tmp_path)) as browser:
        ack = browser.post("/api/chat/start", json={"profile": {"raw_text": "我爸气儿喘不上来。"}}).json()
        assert ack["immediate_alerts"] and "self_immediate_alert" not in ack and not remote.seen
