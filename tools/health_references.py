"""Bounded official-source checks shared by the live risk and nutrition experts.

Network destinations come only from the reviewed catalog or numeric IDs in
public institutional indexes. No user or model text enters an HTTP request.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from functools import cache
import ssl
from html.parser import HTMLParser
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import certifi
import httpx

from tools.care_directory import DEPARTMENTS, candidates
from tools.health_discovery import COLUMNS, KEYWORD_PATTERN, checked_terms, discover
from tools.health_reference_catalog import DIRECTORIES, SOURCES, TRUSTED_HOSTS, Source


_MAX_BYTES = 512 * 1024
_DEADLINE_SECONDS = 4.0
_MAX_CONCURRENT = 4
_WORKERS = ThreadPoolExecutor(max_workers=_MAX_CONCURRENT, thread_name_prefix="health-reference")
_SLOTS = BoundedSemaphore(_MAX_CONCURRENT)


@dataclass
class _Session:
    enabled: bool
    receipts: dict[str | tuple, dict[str, Any]] = field(default_factory=dict)
    listings: dict[str, str] = field(default_factory=dict)


_CURRENT: ContextVar[_Session | None] = ContextVar("health_reference_session", default=None)


@contextmanager
def reference_session(*, enabled: bool = True):
    """Bound each expert turn to two lookups. No cross-user caching."""
    token = _CURRENT.set(_Session(enabled=enabled))
    try:
        yield
    finally:
        _CURRENT.reset(token)


class _Paragraphs(HTMLParser):
    """Hash article paragraphs only. Titles, scripts and keyword matches do not suffice."""

    _IGNORED = {"head", "script", "style", "noscript", "template", "svg", "iframe", "object", "textarea"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.digests: set[str] = set()
        self._skipped: list[str] = []
        self._parts: list[str] | None = None
        self._paragraph_tag: str | None = None

    def handle_starttag(self, tag, attrs):
        if self._skipped:
            if tag == self._skipped[-1]:
                self._skipped.append(tag)
            return
        if tag in self._IGNORED:
            self._skipped.append(tag)
            return
        if tag not in {"p", "div", "span", "article", "section"}:
            return
        attributes = dict(attrs)
        inline_style = "".join((attributes.get("style") or "").lower().split())
        if ("hidden" in attributes or attributes.get("aria-hidden") == "true"
                or "display:none" in inline_style or "visibility:hidden" in inline_style):
            self._skipped.append(tag)
        elif tag == "p" or (tag == "div" and attributes.get("class") == "trans p"):
            self._paragraph_tag = tag
            self._parts = []

    def handle_endtag(self, tag):
        if self._skipped:
            if tag == self._skipped[-1]:
                self._skipped.pop()
        elif tag == self._paragraph_tag and self._parts is not None:
            paragraph = "".join("".join(self._parts).split())
            self.digests.add(sha256(paragraph.encode("utf-8")).hexdigest())
            self._parts = None
            self._paragraph_tag = None

    def handle_data(self, data):
        if not self._skipped and self._parts is not None:
            self._parts.append(data)


def _allowed_url(url: str, *, directory: bool = False) -> bool:
    try:
        address = urlsplit(url)
    except ValueError:
        return False
    return (address.scheme == "https" and address.netloc in TRUSTED_HOSTS and not address.fragment
            and (not address.query or (directory and address.query == "login=false")))


_TLS_LOCK = Lock()


@cache
def _trusted_context():
    # Certifi's CA bundle can take seconds to parse on Windows. Reuse only
    # this read-only trust configuration, never cookies or a request client.
    return ssl.create_default_context(cafile=certifi.where())


def _read_page(url: str, deadline: float, *, discovery: bool = False) -> str:
    # Disable redirects, compression, shared cookies, system proxies and automatic retries.
    headers = {"Accept": "text/html", "Accept-Encoding": "identity",
               "User-Agent": "VitaCouncil/2.0 (education; reference checking)"}
    verification = True
    if discovery:
        with _TLS_LOCK:
            verification = _trusted_context()
    if monotonic() >= deadline:
        return ""
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=3.0,
                      verify=verification, headers=headers) as client:
        with client.stream("GET", url) as response:
            media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if (response.status_code != 200 or media_type != "text/html"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                return ""
            size = response.headers.get("Content-Length")
            if size is not None and (not size.isdigit() or int(size) > _MAX_BYTES):
                return ""
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > _MAX_BYTES or monotonic() >= deadline:
                    return ""
                body.extend(chunk)
    if size is not None and len(body) != int(size):
        return ""
    return body.decode("utf-8")


def _check_page(source: Source, deadline: float) -> str:
    text = _read_page(source.url, deadline)
    if not text:
        return "unavailable"
    parser = _Paragraphs()
    try:
        parser.feed(text)
        parser.close()
    except AssertionError:  # HTMLParser may reject malformed declarations.
        return "unavailable"
    if source.paragraphs and parser.digests.issuperset(source.paragraphs):
        return "verified"
    return "changed" if parser.digests else "unavailable"


def _batch(urls: list[str], deadline: float) -> dict[str, str]:
    """Run bounded parallel GETs with the same cap as reviewed sources."""
    pending = {}
    for url in urls:
        if monotonic() >= deadline or not _allowed_url(url) or not _SLOTS.acquire(blocking=False):
            continue
        try:
            future = _WORKERS.submit(_read_page, url, deadline, discovery=True)
        except RuntimeError:
            _SLOTS.release()
            continue
        future.add_done_callback(lambda _, slots=_SLOTS: slots.release())
        pending[future] = url
    done, late = wait(pending, timeout=max(0.0, deadline - monotonic()))
    for future in late:
        future.cancel()
    pages = {}
    for future in done:
        try:
            raw = future.result()
        except (TimeoutError, httpx.HTTPError, OSError, ValueError):
            continue
        if raw:
            pages[pending[future]] = raw
    return pages


class _OriginalRow(dict):
    """Prove a discovery receipt came from this execution before JSON projection."""

    def __init__(self, row):
        super().__init__(row)
        self._original = dict(row)

    def intact(self):
        return self == self._original


def _discovery(terms: tuple[str, ...], session: _Session | None) -> dict:
    # Budget includes connection setup, both listing and article phases, and
    # slow sites. An unavailable index must not block the archived ID lookup.
    deadline = monotonic() + 2 * _DEADLINE_SECONDS
    cache = session.listings if session is not None else {}
    columns = {c.url for c in COLUMNS}

    def read(urls):
        is_listing = all(url in columns for url in urls)
        cutoff = min(deadline, monotonic() + _DEADLINE_SECONDS)
        pages = _batch([url for url in urls if url not in cache], cutoff)
        if is_listing:
            cache.update(pages)
        return {**{url: cache[url] for url in urls if url in cache}, **pages}

    result = discover(terms, read)
    result["health_references"] = [_OriginalRow(row) for row in result["health_references"]]
    return result


def _verify(topic: str, source: Source) -> dict[str, Any]:
    """Cap caller wait including DNS, TLS and slow streams. No queue on overload."""
    status = "unavailable"
    if _SLOTS.acquire(blocking=False):
        deadline = monotonic() + _DEADLINE_SECONDS
        try:
            future = _WORKERS.submit(_check_page, source, deadline)
        except RuntimeError:
            _SLOTS.release()
        else:
            future.add_done_callback(lambda _, slots=_SLOTS: slots.release())
            try:
                status = future.result(timeout=max(0.0, deadline - monotonic()))
            except (TimeoutError, httpx.HTTPError, OSError, ValueError):
                # HTTP failure details, page text and network configuration stay private.
                future.cancel()
    return _receipt(topic, source, status, datetime.now(timezone.utc).isoformat(timespec="seconds"))


def _receipt(topic: str, source: Source, status: str, checked_at: str) -> dict[str, Any]:
    return {
        "id": source.id, "topic": topic, "title": source.title,
        "organization": source.organization, "url": source.url, "status": status,
        "summary": source.summary if status == "verified" else "",
        "scope": source.scope if status == "verified" else (
            "未匹配已审阅的正文段落，请打开原文核对。" if status == "changed"
            else "本次无法核对原文，仅提供人工查阅入口。"),
        "locator": source.locator, "checked_at": checked_at,
    }


def reference_tool_definitions(*, include_navigation: bool = False) -> list[dict[str, Any]]:
    definitions = [{
        "name": "search_health_references",
        "description": "核查出处，二选一。topic 比对已审阅段落，verified 可引用摘要。查新资料或目录以外的问题仅传 keywords 数组，首词为核心专业名词，其他词辅助筛选。仅在本机匹配卫健委公开栏目，excerpt 返回原文短引，按范围引用。不要传人名、原话、个人指标或网址。",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "enum": sorted(SOURCES)},
                "keywords": {"type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True,
                             "items": {"type": "string", "pattern": KEYWORD_PATTERN}},
            },
            "required": [], "oneOf": [{"required": ["topic"]}, {"required": ["keywords"]}],
            "additionalProperties": False,
        },
    }]
    if include_navigation:
        definitions.append({
            "name": "find_care_directory",
            "description": "仅用户明确需要导航时查本地官方资料。只查入口可仅选 region；北京或上海比较医院时加 department 和本轮原话 request_quote，用户只说区名等地名时用 region_quote 引用所在地片段。明确要比较医师才设 include_doctors=true。未知或其他地区选全国。不查排班余号，不代挂。",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {"type": "string", "enum": ["全国", "北京", "上海"]},
                    "department": {"type": "string", "enum": sorted(DEPARTMENTS)},
                    "request_quote": {"type": "string", "minLength": 2, "maxLength": 140,
                                      "description": "用户明确要求比较医院或医生的原话片段，仅在本机核对。"},
                    "region_quote": {"type": "string", "minLength": 2, "maxLength": 30,
                                     "description": "只在本机核对用户自愿提供的城市或区名，不含详细住址。"},
                    "include_doctors": {"type": "boolean"},
                },
                "dependentRequired": {"department": ["request_quote"], "include_doctors": ["department"],
                                      "region_quote": ["department"]},
                "required": ["region"],
                "additionalProperties": False,
            },
        })
    return definitions


def execute_reference_tool(name: str, args: dict[str, Any], *, user_texts: list[str] | None = None,
                           region_sources: list[str] | None = None) -> dict[str, Any]:
    """Enforce the same input boundary even outside the model tool loop."""
    session = _CURRENT.get()
    if session is not None and not session.enabled:
        return {"status": "safety_priority", "message": "已触发安全提醒，请优先求助，未联网或查询普通门诊。"}
    if name == "search_health_references" and isinstance(args, dict) and set(args) == {"keywords"}:
        terms = checked_terms(args["keywords"])
        if session is None:
            return _discovery(terms, None)
        if terms not in session.receipts:
            if len(session.receipts) >= 2:
                return {"status": "limited", "message": "本轮已核查两个主题，未查询更多资料。请说明证据边界。"}
            session.receipts[terms] = _discovery(terms, session)
        return session.receipts[terms]
    if name == "search_health_references" and isinstance(args, dict) and set(args) == {"topic"}:
        topic = args["topic"]
        if isinstance(topic, str) and topic in SOURCES:
            source = SOURCES[topic]
            if not _allowed_url(source.url):
                return {"status": "unavailable", "health_references": [], "message": "目录地址未通过检查，未联网。"}
            if session is None:
                ref = _verify(topic, source)
            elif topic in session.receipts:
                ref = dict(session.receipts[topic])
            elif len(session.receipts) >= 2:
                return {"status": "limited", "message": "本轮已核查两个主题，未查询更多资料。请说明证据边界。"}
            else:
                ref = _verify(topic, source)
                session.receipts[topic] = dict(ref)
            return {"status": ref["status"], "health_references": [ref]}
    if name == "find_care_directory" and isinstance(args, dict):
        region = args.get("region")
        department = args.get("department")
        quote = args.get("request_quote", "")
        doctors = args.get("include_doctors", False)
        place = args.get("region_quote", region)
        if (set(args) - {"region", "department", "include_doctors", "request_quote", "region_quote"}
                or region not in ("全国", "北京", "上海") or not isinstance(doctors, bool)
                or ("department" in args and (not isinstance(department, str) or department not in DEPARTMENTS))
                or ("include_doctors" in args and not department)
                or ("region_quote" in args and (not department or not isinstance(place, str)
                                                or not 2 <= len(place.strip()) <= 30))
                or (("request_quote" in args or department) and (not isinstance(quote, str)
                    or not 2 <= len(quote.strip()) <= 140))):
            raise ValueError("请核实就医需求、地区和科室，不要输入详细地址或个人证件。")
        if quote and not any(quote in text for text in user_texts or []):
            return {"status": "unverified", "message": "未找到请求导航的用户原话，未列出候选或查询入口。"}
        if department and region != "全国" and (
                (place in {"北京", "上海"} and place != region)
                or not any(place in text for text in (region_sources or user_texts or []))):
            return {"status": "unverified", "message": "未核对到用户自愿提供的城市或区域。可先查全国入口，无需详细住址。"}
        rows = [dict(entry, status="directory") for entry in DIRECTORIES
                if entry["region"] in ("全国", region) and _allowed_url(entry["url"], directory=True)]
        local = []
        if department:
            local = [_OriginalRow(item) for item in candidates(region, department, include_doctors=doctors)
                     if _allowed_url(item["url"], directory=True)]
        limits = "信息仅来自本地整理的官网资料。未查询班次、余号或费用。"
        if department and not local:
            limits += "没有覆盖该地区与科室的医院记录，请使用官方查询入口。"
        if doctors and not any(item["kind"] == "doctor" for item in local):
            limits += "没有可核实的对应医生资料，不推荐具体人名。"
        return {"status": "directory", "care_navigation": local + rows, "message": limits}
    raise ValueError("请选择工具列出的资料主题或地区，不接受自填内容。")


def previous_references(audit: dict | None) -> list[dict[str, Any]]:
    """Read only receipts issued by the preceding turn, never an assistant's prose.

    Historical short quotes are untrusted external text. Their past fetch time
    stays attached. No historical row counts as a current lookup or medical fact.
    """
    if not isinstance(audit, dict):
        return []
    rows, trace = audit.get("health_references"), audit.get("tool_trace")
    if not isinstance(rows, list) or not isinstance(trace, list):
        return []
    historical = []
    for row in rows[:4]:
        if not isinstance(row, dict) or row.get("previous") or not isinstance(row.get("checked_at"), str):
            continue
        try:
            if datetime.fromisoformat(row["checked_at"]).tzinfo is None:
                continue
        except ValueError:
            continue
        receipt = any(isinstance(event, dict) and event.get("kind") == "tool_call"
                      and event.get("tool") == "search_health_references"
                      and isinstance(answer := event.get("result"), dict)
                      and answer.get("status") == row.get("status")
                      and isinstance(answer.get("health_references"), list)
                      and row in answer["health_references"] for event in trace)
        if not receipt:
            continue
        topic = row.get("topic")
        source = SOURCES.get(topic) if isinstance(topic, str) else None
        if source and row == _receipt(topic, source, "verified", row["checked_at"]):
            historical.append(dict(row, previous=True))
        elif topic == "discovery" and row.get("status") == "excerpt":
            from tools.health_discovery import INDEXES
            keys = {"id", "status", "topic", "url", "title", "origin", "organization", "quote", "summary",
                    "support", "scope", "locator", "checked_at", "published_at", "paragraph_sha256", "limitation"}
            if not keys.issuperset(row) or not all(isinstance(v, str) and len(v) < 300 for v in row.values()):
                continue
            article_id = row.get("id", "").removeprefix("article_")
            if not row.get("quote") or row.get("summary") or len(row.get("paragraph_sha256", "")) != 64:
                continue
            try:
                matched = any(col.address(article_id) == row.get("url") and col.publisher == row.get("organization")
                              for col, _ in INDEXES)
            except ValueError:
                continue
            if matched:
                historical.append(dict(row, previous=True))
    return historical


def reference_metadata(trace: list[dict[str, Any]], *, previous: dict | None = None) -> dict[str, list[dict[str, Any]]]:
    """Current checks supersede historical rows. Never carry a care directory."""
    refs = {}
    directories = []
    for event in trace:
        if event.get("kind") != "tool_call":
            continue
        result = event.get("result", {})
        if event.get("tool") == "search_health_references":
            for row in result.get("health_references", []):
                topic, status, checked = row.get("topic"), result.get("status"), row.get("checked_at")
                if (isinstance(row, _OriginalRow) and row.intact() and row["topic"] == "discovery"
                        and status == row["status"] and _allowed_url(row["url"])):
                    refs[row["id"]] = dict(row)
                    continue
                source = SOURCES.get(topic)
                if (source and _allowed_url(source.url) and isinstance(checked, str)
                        and status in {"verified", "changed", "unavailable"}
                        and row == _receipt(topic, source, status, checked)):
                    refs[source.id] = dict(row)
        elif event.get("tool") == "find_care_directory":
            # Never present an earlier city's options as the answer to an
            # unsuccessful correction of the user's location or requirements.
            if result.get("status") != "directory":
                directories = []
                continue
            rows = result.get("care_navigation", [])
            directories = [dict(item) for item in rows
                           if isinstance(item, _OriginalRow) and item.intact()
                           and item.get("kind") in {"department", "doctor"}
                           and _allowed_url(item["url"], directory=True)]
            directories += [dict(entry, status="directory") for entry in DIRECTORIES
                            if _allowed_url(entry["url"], directory=True)
                            and dict(entry, status="directory") in rows]
    for old in previous_references(previous):
        refs.setdefault(old["id"], old)
    return {"health_references": list(refs.values()), "care_navigation": directories}
