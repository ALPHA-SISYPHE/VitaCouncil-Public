"""合成就诊与报告引用，未接入真实模型、医院或预约服务。"""
from __future__ import annotations

import socket
import pytest

from agents.live_risk import execute_tool
from core.schemas import UserHealthProfile
from tools.report_text import REPORT_MEMORY

CARE = "find_care_directory"
VISIT = "build_visit_brief"
CHECK = "validate_health_observations"
LINE = "· 项目 空腹血糖｜日期 2026-12-15｜结果 5.62｜单位 mmol/L｜参考区间 3.90–6.10"
OTHER = LINE.replace("12-15", "12-14").replace("5.62", "3.90")
REPORT = REPORT_MEMORY+"\n体检报告（已核对）\n"+LINE+"\n"+OTHER
ASK = "想比较两家医院"
CONTACT = "电话 000 0000 0000"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args,**kwargs):
        pytest.fail("禁止对外请求")
    monkeypatch.setattr(socket.socket,"connect",deny)
    monkeypatch.setattr(socket,"create_connection",deny)


def location(raw, **kw):
    args = {"department":"内分泌科","region":"上海","request_quote":ASK,**kw}
    return execute_tool(CARE,args,UserHealthProfile(raw_text=raw),prior_user_quotes=["上次方便去上海"])


def test_city_quote_must_be_consistent_with_location_but_never_contain_an_address():
    for raw, place in [("北京海淀区","海淀区"), ("上海浦东新区合成路100号","浦东新区合成路100号"),
                       ("随便看看","随便看看"), ("上海有空，"+CONTACT,CONTACT)]:
        result = location(raw+"，"+ASK,region_quote=place)
        assert result["status"] == "unverified" and not result.get("care_navigation")
        assert place not in str(result)
    assert location("去北京，"+ASK)["status"] == "unverified"
    for place in ["浦东新区","上海","上海市浦东新区"]:
        result = location(place+"，"+ASK,region_quote=place)
        assert result["status"] == "directory"
        assert any(item.get("kind") == "department" for item in result["care_navigation"])
        assert not any(item.get("doctor") for item in result["care_navigation"])


def test_report_or_previous_navigation_cannot_supply_the_current_request():
    for raw in (REPORT, "核对一下这页\n"+REPORT):
        profile = UserHealthProfile(raw_text=raw)
        for args in ({"region":"全国"}, {"region":"上海","request_quote":"检查日期"},
                     {"region":"上海","request_quote":"已核对项目","department":"内分泌科"}):
            result = execute_tool(CARE,args,profile,prior_user_quotes=["上海，"+ASK])
            assert result["status"] == "unverified" and "care_navigation" not in result
    # 用户本轮主动要求，按自愿提供的城市检索。
    result = location(ASK+"\n"+REPORT)
    assert result["status"] == "directory" and "血糖" not in str(result)


def test_urgent_statement_bypasses_routine_navigation_even_with_explicit_location():
    raw = "我现在持续胸口痛，喘不过气。上海，"+ASK
    assert location(raw)["status"] == "safety_priority"
    result = execute_tool(VISIT,{"concern":ASK},UserHealthProfile(raw_text=raw))
    assert result["status"] == "safety_priority" and not result.get("brief")


def test_visit_sheet_excludes_contact_details_preserves_dates_and_results():
    purpose = "门诊要带什么"
    day = "2026-12-14 开始不舒服"
    profile = UserHealthProfile(raw_text="\n".join([purpose,day,CONTACT,REPORT]),medications=["合成药盒",CONTACT])
    result = execute_tool(VISIT,{"concern":purpose,"notes":[day,CONTACT],
        "questions":["需要带原件吗？","请联系"+CONTACT]},profile)
    assert result["status"] == "ready" and CONTACT not in str(result)
    sheet = result["brief"]
    assert sheet["notes"] == [day] and sheet["questions_to_clarify"] == ["需要带原件吗？"]
    assert sheet["provided_medications"] == ["合成药盒"]
    assert [(x["date"],x["value"]) for x in sheet["provided_labs"]] == [
        ("2026-12-15","5.62"), ("2026-12-14","3.90")]


def test_observation_cannot_mix_reference_bound_from_one_date_with_result_from_another():
    profile = UserHealthProfile(raw_text=REPORT)
    def observe(quote, value):
        item = dict(domain="glucose",quote=quote,subject="self",measurement="fasting",timing="current",
                    unit="mmol/L",value=value)
        return execute_tool(CHECK,{"observations":[item]},profile)
    assert observe(LINE,5.62)["findings"]
    assert observe(OTHER,3.90)["findings"]
    assert not observe(LINE,3.90)["findings"]
    assert not observe("单位 mmol/L｜参考区间 3.90–6.10",3.90)["findings"]
