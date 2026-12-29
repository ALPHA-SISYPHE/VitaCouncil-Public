"""按名称或具体活动编码查 2024 Adult Compendium，线上只请求固定栏目页。"""

from __future__ import annotations

from functools import lru_cache
import json
from math import isfinite
from pathlib import Path
import re
from threading import Lock
from time import monotonic

import httpx
from lxml import etree, html

_SECTIONS = {
    "01": "bicycling", "02": "conditioning-exercise", "03": "dancing", "05": "home-activities",
    "11": "occupation", "12": "running", "15": "sports", "16": "transportation",
    "17": "walking", "18": "water-activities", "19": "winter-activities",
}
_ROOT = "https://pacompendium.com/"
METHOD_URL = _ROOT + "unite-conversions/"
# 仅缓存同一版本的公开条目。无个人参数、搜索词和用户记录，不将网络文本作为指令。
_ONLINE: dict[str, dict] = {}
_LOCK = Lock()


def guidance_reference(topic):
    """可追溯到编辑时核对的公开资料，不能冒称运行时重新访问或逐字匹配。"""
    info = {
        "sprain": (
            "英国国家医疗服务体系 NHS", "扭伤、拉伤后，何时应及时就医",
            "https://www.nhs.uk/conditions/sprains-and-strains/",
            "Urgent advice",
            "疼痛或肿胀加重、不能承重或行走困难时，应暂停相关运动并及时就医。",
            "供判断伤后需要复评的信号，无法据此诊断或确认可以恢复训练。",
        ),
        "intensity": (
            "美国疾控中心 CDC", "用说话和呼吸判断运动强度",
            "https://www.cdc.gov/physical-activity-basics/measuring/index.html",
            "Relative intensity · Talk Test",
            "中等强度有氧活动时通常还能交谈。只能说几个字就得换气时，强度往往已经较高。",
            "感受因人而异。群体平均强度不能替代个人体力评估。",
        ),
        "energy": (
            "Compendium of Physical Activities", "活动强度与能量换算",
            METHOD_URL, "MET 换算",
            "活动时段总消耗按 MET × 3.5 × 体重（公斤）÷ 200 × 实际活动分钟估算。"
            "额外消耗再扣除这段时间约 1 MET 的静息部分。",
            "本工具选用 2024 年成人表，仅适用于 19–59 岁的群体估算。候场和长时间休息另计。",
        ),
    }
    organization, title, url, locator, summary, limitation = info[topic]
    return {"id": f"activity-{topic}", "title": title, "organization": organization, "url": url,
            "status": "catalog", "locator": locator, "summary": summary, "limitation": limitation,
            "scope": "本地保存的资料摘要，本轮未重新联网核对。", "checked_at": "2026-12-27"}


def source_reference(row):
    """只引用经过编码和数值约束的活动条目。"""
    ref = get_reference(row["source_code"])
    return {"id": "met-" + ref["code"], "title": ref["name"] + "的运动强度参考",
            "organization": "2024 Adult Compendium", "url": ref["url"], "status": "catalog",
            "locator": "活动编码 " + ref["code"], "summary": f"{ref['effort']}，参考强度 {ref['met']:g} MET。",
            "scope": "19–59 岁一般成人。活动方式或用力程度不同，估值会有出入。",
            "limitation": "这是群体参考值，不能证明某个动作适合个人伤情。"}


def section_url(section: str) -> str:
    if section not in _SECTIONS.values():
        raise ValueError("请从 2024 成人纲要的公开运动栏目中选择。")
    return _ROOT + section + "/"


def _check_code(code):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{5}", code) or code[:2] not in _SECTIONS:
        raise ValueError("请使用查询返回的五位活动编码。")


@lru_cache(maxsize=1)
def catalog() -> dict[str, dict]:
    data = Path(__file__).resolve().parents[1] / "data" / "activity_references.json"
    rows = {}
    for row in json.loads(data.read_text(encoding="utf-8"))["rows"]:
        code, met = row["code"], row["met"]
        _check_code(code)
        if code in rows or type(met) not in (float, int) or not 1 <= met <= 30 or not isfinite(met):
            raise ValueError("活动资料有重复编码或无效数值。")
        rows[code] = {**row, "url": section_url(_SECTIONS[code[:2]])}
    return rows


def get_reference(code: str) -> dict:
    """复算不再发起网络请求。重启后如缺少在线条目须重新核对，绝不采用模型自填数值。"""
    _check_code(code)
    row = catalog().get(code) or _ONLINE.get(code)
    if not row:
        raise ValueError("尚未核验该编码。请先用 find_activity 查同类运动，必要时选择 online_section。")
    return dict(row)


def _read_page(section: str) -> bytes:
    url = section_url(section)
    start, raw = monotonic(), bytearray()
    with httpx.Client(follow_redirects=False, timeout=2.5, trust_env=False) as client:
        with client.stream("GET", url, headers={"Accept": "text/html"}) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                raise ValueError("公开栏目暂不可用")
            for chunk in response.iter_bytes():
                if monotonic() - start > 3.5 or len(raw) + len(chunk) > 768 * 1024:
                    raise ValueError("栏目读取超时或过大")
                raw.extend(chunk)
    return bytes(raw)


def _section_rows(section: str, raw: bytes) -> dict:
    url = section_url(section)
    doc = html.document_fromstring(raw, parser=html.HTMLParser(
        no_network=True, remove_comments=True, huge_tree=False, encoding="utf-8"))
    for node in doc.xpath("//script|//iframe|//style|//template|//svg|//noscript|//*[@hidden]"):
        if node is not doc:
            node.drop_tree()
    table = {}
    for tr in doc.xpath("//table//tr"):
        cols = [" ".join(td.text_content().split()) for td in tr.xpath("./td")]
        if len(cols) != 3:
            continue
        code, value, label = cols
        if (not re.fullmatch(r"[0-9]{5}", code) or _SECTIONS.get(code[:2]) != section
                or not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,2})?", value) or not 1 <= float(value) <= 30
                or not 2 <= len(label) <= 240 or re.search(r"[<>{}\[\]\\]|://", label)):
            continue
        if code in table or code in catalog() and catalog()[code]["met"] != float(value):
            raise ValueError("该栏目与本地条目不一致，暂不采用新增数值。")
        table[code] = {"code": code, "met": float(value), "name": label[:100],
                       "effort": label[:100], "url": url, "online": True}
    if not table:
        raise ValueError("未找到可核验的条目")
    return table


def _rank(term, row):
    name, effort = row["name"].casefold(), row["effort"].casefold()
    terms = row.get("aliases", "").casefold()
    if term in (row["code"], name):
        return 4
    if term in name:
        return 3
    if term in terms.split():
        return 2
    return int(term in terms or term in effort)


def find_activity(args: dict, *, allow_online=False, checked_sections=None):
    term = args.get("term")
    if not isinstance(term, str) or not 1 <= len(term.strip()) <= 48:
        raise ValueError("请给简短运动名称、英文检索词或五位活动编码。")
    term = term.strip().casefold()
    rows = dict(catalog())
    section = args.get("online_section")
    note = "按 2024 成人纲要（19–59 岁）估计群体平均值。请选择与动作、强度最接近的条目。"
    if section is not None:
        section_url(section)
        if not allow_online:
            note += "本轮未联网，以下仅为本地可查条目。"
        elif checked_sections is not None and section not in checked_sections and len(checked_sections) >= 2:
            note += "本轮已查过两个栏目，仅返回本地可查条目。"
        else:
            try:
                if checked_sections is not None and section in checked_sections:
                    online = checked_sections[section]
                    if online is None:
                        raise ValueError("本轮未能核对该栏目")
                else:
                    if checked_sections is not None:
                        checked_sections[section] = None
                    online = _section_rows(section, _read_page(section))
                    with _LOCK:
                        if any(code in _ONLINE and _ONLINE[code] != row for code, row in online.items()):
                            raise ValueError("与前次核对的线上版本不同，暂不采用")
                        _ONLINE.update(online)
                    if checked_sections is not None:
                        checked_sections[section] = online
                for code, row in online.items():
                    if code in rows:
                        rows[code] = {**rows[code], "aliases": rows[code]["aliases"] + " " + row["name"]}
                    else:
                        rows[code] = row
                note += "已核对官方栏目，检索词在本地匹配。"
            except (httpx.HTTPError, OSError, ValueError, etree.LxmlError):
                note += "官方栏目暂未核实，只使用本地已核对的条目。"
    matches = [(_rank(term, row), row) for row in rows.values()]
    selected = [row for score, row in sorted(matches, key=lambda pair: -pair[0]) if score][:8]
    return {"status": "ok", "note": note,
            "matches": [{key: value for key, value in row.items() if key != "aliases"} for row in selected],
            **({"suggestion": "改用同类运动或英文短词查公开栏目。类比时保留原运动名，明确说明与参考项目的差异。"}
               if not selected else {})}


def find_tool():
    return {
        "name": "find_activity",
        "description": "按运动名、英文短词或编码查成人纲要的强度与来源。场地器械字段齐全的可直接用 name 排程。"
                       "本地缺关键资料时可选 online_section，仅请求固定官方栏目，在本地按英文短词搜索。",
        "parameters": {"type": "object", "additionalProperties": False,
                       "properties": {"term": {"type": "string", "minLength": 1, "maxLength": 48},
                                      "online_section": {"type": "string", "enum": list(_SECTIONS.values())}},
                       "required": ["term"]},
    }


def intensity(met):
    return "high" if met >= 6 else "medium" if met >= 3 else "low"


def scheduled_activities():
    """可核验强度和常用场地的项目才自动入候选。运动时长是起始建议，不属于来源数值。"""
    for code, row in catalog().items():
        if not row.get("scene"):
            continue
        yield {
            "name": row["name"], "met": row["met"], "intensity": intensity(row["met"]),
            "duration_min": 15 if row["met"] >= 6 else 20,
            "scene": row["scene"], "equipment": row["equipment"], "knee_safe": False,
            "source_code": code, "source_url": row["url"], "effort": row["effort"],
            "reason": "尚未确认该项目适合当前膝部情况，先不使用", "replacement": "整理拉伸",
        }
