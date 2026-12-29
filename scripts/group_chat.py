"""VitaCouncil 本机群聊客户端。只读取服务端允许公开的文字，不在终端运行专家。

    with ChatClient(port=8052) as chat:
        chat.send("你好")
        snapshot = chat.wait(timeout=300)

send 只等写入回执。运行中再 send 即插话，poll 刷新一次，wait 等待结束或澄清。
"""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sys
import threading
import time
import tomllib
from typing import NamedTuple

import httpx


HELP = """直接输入即可提问、追问或在回复中插话。可点名 @营养师、@健康顾问（也可用 @风控专家）、@行动教练。
/reply 2 内容    引用消息 #2，可同时点名
/plan            只读本轮已发布的逐日餐单、费用和活动，不调用模型
/reviews         查看本轮收起的后台复核
/skip            跳过本轮澄清。直接输入可回答，两题之间用 | 分隔
/interrupt 内容  立即补充条件，适用于管道输入
/wait            等到本轮结束或需要你回答
/refresh         重新读取当前进度，不会重发消息
/cancel          停止本轮，保留对话
/new             停止未完的讨论，另起话题
/quit            退出群聊"""
ROLES = {"nutritionist": "营养师", "risk_auditor": "健康顾问", "fitness_schedule": "行动教练"}
TOOLS = {"nutritionist": "餐单", "risk_auditor": "风险", "fitness_schedule": "日程"}
WITHHELD = {"held": "已暂停", "withdrawn": "已撤回", "replaced": "已有新版"}
CHECKS = {"draft": "待核对，勿执行", "opinion": "专业意见", "verified": "已核验",
          "timing": "仅核对了外食时段，菜品和费用未知",
          "partial": "餐食已核对，部分餐时待定。请勿按候选时间执行"}
VERIFICATION = {"draft": "draft", "opinion": "opinion", "published": "verified", "replaced": "draft"}
ACTIVE = {"running", "waiting_clarification"}
TERMINAL = {"completed", "failed"}
CONFIG = Path(__file__).resolve().parents[1] / "model.toml"
SLOTS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}
SCENES = {"home": "在家", "takeaway": "外卖", "canteen": "食堂", "convenience": "便利店"}
WEEK = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class ChatError(Exception):
    """可交给用户的错误，不能夹带 HTTP 错误体或输入内容。"""


class Expired(ChatError):
    """临时会话已不可用。"""


class Displayed(NamedTuple):
    number: int
    author: str
    text: str
    note: str
    version: int


def configured_port() -> int:
    try:
        settings = tomllib.loads(CONFIG.read_text(encoding="utf-8-sig"))
        return settings["ports"][settings["provider"]]
    except FileNotFoundError:
        return 8052
    except (OSError, ValueError, KeyError, TypeError):
        raise ChatError("无法从 model.toml 读取端口。请检查配置或指定 --port。") from None


def plain(text: str) -> str:
    """保留段落、数字和删除线，只去掉常见强调标记及终端控制字符。"""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text.replace("\r\n", "\n"))
    return re.sub(r"\*\*([^\n]+?)\*\*", r"\1", text).strip()


def _verified_pair(card, status, check):
    """正式餐单的核验范围须和这张卡的餐时状态一致。不能把候选时刻当成已发布日程。"""
    if status == "published" and "meals" in card:
        meals = card["meals"]
        if not isinstance(meals, list) or not all(isinstance(m, dict) and type(m.get("pending")) is bool
                                                  for m in meals):
            return False
        if any(m["pending"] for m in meals):
            return card.get("role") == "nutritionist" and check == "partial"
        if check == "timing":
            return bool(meals) and card.get("role") == "nutritionist" and all(
                m.get("cost") is None and not m.get("title") for m in meals)
    return status in VERIFICATION and VERIFICATION[status] == check


def _published(cards, role, superseded):
    """卡片只用于核对发布权限、版本和对应餐位。展示内容仅取本轮终版。"""
    matches = [(key, c) for key, c in cards.items() if c.get("role") == role and c.get("status") == "published"]
    if len(matches) == 1:
        key, card = matches[0]
        if (key not in superseded and not card.get("blocked") and card.get("public_text")
                and type(card.get("version")) is int and card["version"] > 0
                and card.get("source") in ("expert", "tool", "review")
                and _verified_pair(card, "published", card.get("verification"))):
            return card
    return None


def _period(artifact, key):
    dates = sorted(artifact[key])
    size = artifact.get("period_days") if artifact.get("period_days") is not None else 7
    parsed = [date.fromisoformat(day) for day in dates]
    if (type(size) is not int or not 1 <= size <= 366 or len(dates) != size
            or [day.isoformat() for day in parsed] != dates or (parsed[-1] - parsed[0]).days != size - 1):
        raise ValueError
    return dates


def _times(row):
    start, end = row["start_time"], row["end_time"]
    if not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in (start, end)) or start >= end:
        raise ValueError
    return start, end


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def _rmb(value):
    if type(value) not in (int, float):
        raise ValueError
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal("0.01")):
        raise ValueError
    return amount


def _meal_day(day, menu, checks):
    """实付、估算与未知分开。合并付款只计一次，不向各餐分摊。"""
    meals = menu["meals"]
    slots = {meal["meal_slot"] for meal in meals}
    if not slots <= SLOTS.keys() or len(slots) != len(meals):
        raise ValueError
    rows, paid_slots, prices, paid = [], set(), [], []
    for group in menu.get("payment_groups", []):
        grouped = group["meal_slots"]
        if (group["date"] != day or not grouped or len(grouped) != len(set(grouped))
                or not set(grouped) <= SLOTS.keys() or paid_slots.intersection(grouped)):
            raise ValueError
        paid_slots.update(grouped)
        prices.append(_rmb(group["amount_rmb"]))
        paid.append(prices[-1])
        rows.append("、".join(SLOTS[s] for s in grouped) + f"合并实付 {prices[-1]:.2f} 元")
    missing = estimated = False
    lines = []
    times = []
    for meal in sorted(meals, key=lambda m: list(SLOTS).index(m["meal_slot"])):
        slot, kind, scene = meal["meal_slot"], meal["meal_kind"], meal.get("scene")
        recorded = meal.get("recorded", False)
        if type(recorded) is not bool or (slot in paid_slots and (kind != "external" or meal["cost_rmb"] is not None)):
            raise ValueError
        start, end = _times(meal)
        time_label = "已记录" if recorded or slot in paid_slots else "餐时待定" if meal.get("pending_time") else f"{start}–{end}"
        if kind == "catalog":
            serving = meal.get("serving") or {}
            description = serving.get("order") or "、".join(meal["foods"]) or serving.get("title")
            if not isinstance(description, str) or not description.strip():
                raise ValueError
        elif kind == "external":
            description = "外部餐食，内容未知"
        elif kind == "skipped":
            if recorded or meal.get("cost_rmb") is not None:
                raise ValueError
            lines.append(f"{SLOTS[slot]}  未安排")
            missing = True
            continue
        else:
            raise ValueError
        if slot in paid_slots:
            price = "合并实付"
        elif meal.get("cost_rmb") is None:
            missing, price = True, "费用未知"
        else:
            amount = _rmb(meal["cost_rmb"])
            prices.append(amount)
            if recorded:
                paid.append(amount)
            estimated |= not recorded
            label = "实付" if recorded else "本人提供" if meal.get("price_type") == "user_reported" else "估价"
            if not recorded and scene == "home" and any(i.get("from_stock") for i in
                                                        (meal.get("serving") or {}).get("ingredients", [])):
                label = "食材估值"
            price = f"{label} {amount:.2f} 元"
        if not (recorded or slot in paid_slots or meal.get("pending_time")):
            if any(start < t1 and t0 < end for t0, t1 in times):
                raise ValueError
            times.append((start, end))
        label = " ".join(filter(None, (SLOTS[slot], SCENES.get(scene))))
        lines.append(f"{time_label}  {label}  {description} · {price}")
        if (kind == "catalog" and scene == "canteen" and not recorded and not meal.get("pending_time")
                and (day, slot, start, end) in checks):
            lines.append(f"  请先确认食堂 {start} 能否打到饭。")
    total = sum(prices, Decimal(0))
    if menu.get("actual_spend_rmb") is not None and _rmb(menu["actual_spend_rmb"]) != sum(paid, Decimal(0)):
        raise ValueError
    if any(menu.get(key) is not None and _rmb(menu[key]) != total for key in ("total_cost_rmb", "known_cost_subtotal_rmb")):
        raise ValueError
    if prices:
        complete = not missing and len(slots | paid_slots) == 3 and menu.get("total_cost_rmb") is not None
        title = "全天餐费" if complete else "已知餐费小计"
        title += "预计" if estimated else "实付"
        budget = f" · 预算 {_rmb(menu['daily_budget_rmb']):.2f} 元" if menu.get("daily_budget_rmb") is not None else ""
        rows.append(f"{title} {total:.2f} 元{budget}")
    else:
        rows.append("餐费未知")
    if (menu.get("budget_passed") is False or any(m.get("budget_passed") is False for m in meals)
            or menu.get("daily_budget_rmb") is not None and total > _rmb(menu["daily_budget_rmb"])):
        rows.append("超出预算，请先调整。")
    return lines + rows


def _menu_rows(plan, card):
    artifact = plan["meal_plan"]
    days = _period(artifact, "daily_plans")
    checks = {(c["date"], c["meal_slot"], c["start_time"], c["end_time"]) for c in plan.get("canteen_checks", [])}
    index = {(m["date"], m["index"]): m for m in card["meals"]}
    if len(index) != len(card["meals"]):
        raise ValueError
    result = {}
    for day in days:
        menu = artifact["daily_plans"][day]
        for i, meal in enumerate(menu["meals"]):
            if card["verification"] == "timing" and (meal["meal_kind"] != "external" or meal["cost_rmb"] is not None):
                raise ValueError
            row = index.pop((day, i))
            if (row["slot"] != meal["meal_slot"] or (row["start"], row["end"]) != _times(meal)
                    or row["pending"] is not bool(meal.get("pending_time")) or row["cost"] != meal["cost_rmb"]
                    or row.get("title") != (meal.get("serving") or {}).get("title")):
                raise ValueError
        if menu["meals"]:
            result[day] = _meal_day(day, menu, checks)
    if index:
        raise ValueError
    return result


def _activity_rows(plan, card, menu):
    artifact = plan["exercise_and_schedule"]
    days = _period(artifact, "daily_totals")
    sessions = artifact["exercise_sessions"]
    if len(sessions) != len(card["actions"]):
        raise ValueError
    result = {}
    times = {}
    replaced = {(r["date"], r["replaces_start_time"]) for r in artifact.get("activity_log", [])
                if r.get("replaces_start_time")}
    for entry, row in zip(sessions, card["actions"]):
        day = entry.get("date")
        start, end = _times(entry)
        if (entry.get("end_day_of_week") is not None or entry.get("is_fixed") is not False
                or (day, start, end, entry["label"]) != (row.get("date"), row["start"], row["end"], row["title"])):
            raise ValueError
        if day is None:
            # 旧的单周记录可能只有星期。跨周出现同名星期时不能猜测对应日期。
            day, = [d for d in days if WEEK[date.fromisoformat(d).weekday()] == entry["day_of_week"]]
        if day not in days or entry["day_of_week"] != WEEK[date.fromisoformat(day).weekday()]:
            raise ValueError
        if (day, start) in replaced:
            continue
        timing = "时间待定" if entry.get("pending_time") else f"{start}–{end}"
        if not entry.get("pending_time"):
            spans = times.setdefault(day, [])
            if any(start < t1 and t0 < end for t0, t1 in spans):
                raise ValueError
            spans.append((start, end))
            if day in menu:
                meals = plan["meal_plan"]["daily_plans"][day]["meals"]
                if any(m["meal_kind"] != "skipped" and not m.get("recorded") and
                       m["start_time"] < end and start < m["end_time"] for m in meals):
                    raise ValueError
            timing += f"（{_minutes(end) - _minutes(start)} 分钟）"
        guide = {} if entry.get("pending_time") else entry.get("guide") or {}
        detail = " · ".join(t for t in (entry["label"], guide.get("effort"), guide.get("cue")) if t)
        result.setdefault(day, []).append(f"{timing}  {detail}")
    return result


def plan_text(snapshot, *, today=None):
    """只读本轮已发布计划。分开检查饮食与活动，异步停练不能被餐单解除。"""
    plan = snapshot.get("final_plan") or {}
    thread = snapshot.get("group_thread") or {}
    if snapshot.get("status") != "completed" or not plan or thread.get("protocol") != 2:
        return "", "本轮没有可查看的已发布计划。"
    stop = plan.get("exercise_stop")
    notes = [*snapshot.get("immediate_alerts", []), *plan.get("risk_redlines", []),
             *plan.get("uncertainty_clinic_list", [])]
    if stop:
        notes.insert(0, stop)
    if (snapshot.get("expired") or snapshot.get("safety_interrupted") or snapshot.get("self_immediate_alert")
            or snapshot.get("immediate_alerts") or snapshot.get("pending_changes")
            or snapshot.get("pending_clarification") or thread.get("waiting") or thread.get("pending_plan")
            or plan.get("quarantine_notes") or plan.get("prior_plan_session_id")):
        return "", "\n".join([*notes, "本轮未发布可直接使用的新计划。"])
    cards = thread.get("cards", {})
    superseded = snapshot.get("superseded", [])
    nutrition = _published(cards, "nutritionist", superseded)
    activity = _published(cards, "fitness_schedule", superseded)
    fitness = plan.get("exercise_and_schedule") or {}
    sessions = fitness.get("exercise_sessions", [])
    conflicts = plan.get("unresolved_conflicts", [])
    partial = nutrition and nutrition["verification"] == "partial"
    if conflicts and not (partial and all(c.get("localized") is True and c.get("code") == "SCHEDULE_COLLISION"
                                          for c in conflicts)):
        return "", "\n".join([*notes, "计划仍有未解决的冲突，请先核对。"])
    paused = stop or snapshot.get("activity_paused") or plan.get("reply_source") == "safety"
    if paused:
        if not stop:
            notes.append("运动已暂停，请勿沿用原安排。")
        if not (stop and plan.get("independent_meals") is True and not sessions and not fitness.get("activity_log")
                and not partial and not plan.get("risk_redlines") and not conflicts and not snapshot.get("activity_paused")):
            return "", "\n".join([*notes, "暂不展示可执行的计划。"])
        notes.append("仅展示独立核对过的餐单。")
    menu, actions = {}, {}
    if plan.get("meal_plan"):
        if nutrition:
            try:
                menu = _menu_rows(plan, nutrition)
            except (InvalidOperation, KeyError, TypeError, ValueError, AttributeError):
                pass
        if not menu:
            notes.append("本轮餐单、费用或发布状态仍需核对，暂不展示。")
        elif partial:
            notes.append(CHECKS["partial"] + "。")
    if sessions:
        if activity and not partial and not conflicts and not (plan.get("meal_plan") and not menu):
            try:
                actions = _activity_rows(plan, activity, menu)
            except (KeyError, TypeError, ValueError, AttributeError):
                actions = {}
        if not actions:
            notes.append("活动时间或发布记录仍需核对，暂不展示运动安排。")
    if not menu and not actions:
        return "", "\n".join(notes) or "本轮没有已发布的餐单或活动。"
    timing_only = bool(menu and nutrition["verification"] == "timing")
    if timing_only:
        notes.append(CHECKS["timing"] + "。")
    elif menu:
        notes.append("份量仅作搭配参考。估价以实际结算为准。")
        if any(m.get("scene") == "takeaway" for day in plan["meal_plan"]["daily_plans"].values() for m in day["meals"]):
            notes.append("外卖请核对含配送及打包费的总价。")
    output = list(dict.fromkeys(notes))
    dates = sorted(menu.keys() | actions.keys())
    for day in dates:
        when = date.fromisoformat(day)
        past = when < (today or date.today())
        suffix = " · 已过期，仅供回看" if past else ""
        output.extend(["", f"{day} 周{'一二三四五六日'[when.weekday()]}{suffix}", *menu.get(day, []), *actions.get(day, [])])
    label = "和".join(s for s in (("外食时段" if timing_only else "餐单") if menu else "", "活动" if actions else "") if s)
    return label, "\n".join(output).strip()


def debug_record(snapshot):
    """只投影定位与核验字段，不输出原始发言、提示、工具参数或证据内容。"""
    def select(row, keys):
        return {key: row[key] for key in keys.split() if row.get(key) is not None}

    data = select(snapshot, "session_id status elapsed_ms")
    data["usage"] = select(snapshot.get("total_token_usage", {}),
                           "prompt_tokens completion_tokens total_tokens llm_calls estimated_cost_rmb")
    data["dispatch"] = [select(step, "step_index action target_expert result_artifact_id triggered_by_conflicts")
                        for step in snapshot.get("dispatch_logs", [])]
    data["evidence"] = [select(item, "evidence_id source_type created_by verification_status")
                        for item in snapshot.get("evidences", [])]
    data["tools"] = []
    for row in snapshot.get("artifacts", []):
        artifact = row.get("structured_artifact") or {}
        audit = artifact.get("planning_audit") or artifact.get("assessment_metadata") or {}
        for event in audit.get("tool_trace") or []:
            if isinstance(event, dict) and event.get("kind") == "tool_call" and event.get("tool"):
                data["tools"].append({**select(row, "artifact_id expert_id"), "tool": event["tool"]})
    return data


class Transcript:
    """编号只在本地显示。提交引用时仅传原始轮次、产物及版本指针。"""

    def __init__(self, out):
        self.out = out
        self.next_number = 1
        self.targets = {}
        self.old_service = False
        self.plan_hint = False
        self.reset_turn()

    def reset_turn(self):
        self.cards = {}
        self.replaced = set()
        self.numbers = {}
        self.held = {}
        self.alerts = set()
        self.pending = []
        self.paused = False
        self.questions = ()
        self.ended = False
        self.pending_noted = False
        self.changes = {}
        self.reviews = {}
        self.plan = None

    def show_reviews(self):
        if not self.reviews:
            self.message("系统", "本轮没有收起的可公开复核记录。")
        for key, (entry, target) in self.reviews.items():
            if key not in self.cards:
                n = self.number(target)
                self.numbers[key] = n
                self.cards[key] = entry._replace(number=n)
            row = self.cards[key]
            self.message(row.author, row.text, row.number, "后台复核 · " + row.note)

    def message(self, author, text, number=None, note=""):
        label = f"[{author}]"
        if number is not None:
            label += f" #{number}"
        if note:
            label += f" · {note}"
        print(f"{label}\n{plain(text)}\n", file=self.out, flush=True)

    def _changes(self):
        """一次插话可能同时影响数张卡。保留各自的定位和状态，只提示一次。"""
        if self.changes:
            lines = ["、".join(f"#{n}" for n in numbers) + " " + change for change, numbers in self.changes.items()]
            self.message("系统", "\n".join(lines))
            self.changes.clear()

    def _discussion_update(self, card, cards):
        """只把同轮同作者的明确修订合在一起。暂停、撤回、正式计划仍单独提醒。"""
        if (card.get("status") != "opinion" or card.get("source") != "expert" or not card.get("discussion")
                or card.get("meals") or card.get("actions") or card.get("pending_check") or self.paused):
            return None
        original = next((i.get("artifact") for i in card.get("links", []) if i.get("relation") == "revision"), None)
        old = cards.get(original, {})
        number = self.numbers.get(original)
        label = f"{WITHHELD['replaced']}，请勿沿用。"
        retired = self.changes.get(label, [])
        if (number not in retired or old.get("status") != "replaced" or old.get("verification") != "draft"
                or old.get("blocked") or not old.get("public_text") or old.get("source") != "expert"
                or old.get("role") != card["role"] or old.get("version") != card["version"] - 1
                or old.get("meals") or old.get("actions") or old.get("pending_check")):
            return None
        retired.remove(number)
        if not retired:
            self.changes.pop(label)
        return number

    def number(self, target=None):
        n = self.next_number
        self.next_number += 1
        if target:
            self.targets[n] = target
        return n

    def notice(self, data):
        for text in data.get("immediate_alerts", []):
            if text and text not in self.alerts:
                self.alerts.add(text)
                self.message("安全提示", text)
        paused = bool(data.get("activity_paused"))
        if paused and not self.paused:
            self.message("系统", "活动安排正在重新核对，请先暂停沿用。")
        self.paused = paused

    def _card(self, sid, key, cards, superseded, fold=False):
        card = cards.get(key, {})
        role, source, status = card.get("role"), card.get("source"), card.get("status")
        check, version = card.get("verification"), card.get("version")
        previous = self.cards.get(key)
        if key in self.replaced:
            return
        if card.get("urgent_notice") and not card.get("blocked"):
            self.notice({"immediate_alerts": [card["urgent_notice"]], "activity_paused": self.paused})
        if superseded and status != "replaced":
            status = "withdrawn"
        body = plain(card.get("public_text") or "")
        # 插话处理期间原卡会临时收起。同版重新公开后恢复原编号，避免再读一遍。
        if check == "withheld" and status in ("opinion", "draft", "published") and not card.get("blocked"):
            if previous:
                self.held[key] = self.cards.pop(key)
                self.targets.pop(previous.number, None)
                self.changes.setdefault("暂停沿用，正在核对新条件。", []).append(previous.number)
            return
        restored = self.held.pop(key, None)
        previous = previous or restored
        # 旧服务、未知来源或非公开卡都不能用事件、产物或引用摘录补正文。
        if (role not in ROLES or source not in ("expert", "tool", "review")
                or type(version) is not int or version < 1 or card.get("blocked")
                or not _verified_pair(card, status, check) or not body
                # 已打印后撤回的原件重现时仍沿用原编号，只在首次加载整段历史时打印旧稿。
                or status == "replaced" and key in self.numbers or previous and previous.version != version):
            if previous:
                n = previous.number
                self.changes.setdefault(f"{WITHHELD.get(status, '已暂停')}，请勿沿用。", []).append(n)
                self.targets.pop(n, None)
                self.cards.pop(key, None)
                if status == "replaced":
                    self.replaced.add(key)
            return
        author = ROLES[role] if source == "expert" else TOOLS[role] + ("工具" if source == "tool" else "程序复核")
        if self.paused and role == "fitness_schedule" and status != "opinion":
            return
        target = dict(kind="expert", session_id=sid, artifact_id=key, version=version)
        quotable = status != "replaced" and (source != "review" or card.get("reviewed_from"))
        note = "已有新版，勿沿用" if status == "replaced" else CHECKS[check]
        if check == "opinion" and source != "expert":
            note = "核对记录"
        unverified = role == "risk_auditor" and card.get("risk_basis") is False
        if unverified:
            note += " · 安全依据待核实，不能视为放行"
        # 仅凭 review 来源不能认定为静默任务。已显示、曾暂停或需要用户注意的卡均正常更新。
        if (fold and card.get("background") is True and not card.get("urgent_notice") and not self.alerts
                and not card.get("pending_check") and status != "replaced" and check != "partial"):
            self.reviews[key] = (Displayed(0, author, body, note, version), target if quotable else None)
            if not previous and key not in self.numbers:
                return
        n = previous.number if previous else self.number()
        self.numbers[key] = n
        if quotable:
            self.targets[n] = target
        # pending_check 在同轮多张卡上重复，不能把它当成每位专家各自发出的警告。
        if not self.pending_noted and card.get("pending_check"):
            self.pending_noted = True
            self.message("提示", "本轮部分依据待确认，讨论意见不能作为安全许可。")
        current = Displayed(n, author, body, note, version)
        if not restored and current == previous:
            return
        if status == "replaced":
            self.replaced.add(key)
        else:
            self.cards[key] = current
        if previous and previous.author == author and previous.text == body:
            self.changes.setdefault(f"更新为{note}。", []).append(n)
        else:
            updated = self._discussion_update(card, cards)
            self._changes()
            details = ["已更新"] if previous else []
            if source == "expert" and (peer := card.get("mention")) in ROLES and peer != role:
                details.append("@" + ROLES[peer])
            if card.get("reference_only"):
                details.append("一般参考 · 未发布计划")
            if status != "opinion" or unverified:
                details.append(note)
            if version > 1 and not updated:
                details.append(f"第 {version} 版")
            for link in card.get("links", []):
                if updated and link.get("relation") == "revision":
                    continue
                relation = {"response": "回应", "conflict": "核对冲突", "revision": "修订自"}.get(link.get("relation"))
                origin = self.numbers.get(link.get("artifact"))
                if relation and origin and origin < n:
                    details.append(f"{relation} #{origin}")
                    break
            if updated:
                details.append(f"更新 #{updated}，请勿沿用旧建议")
            self.message(author, body, n, " · ".join(details))

    def render(self, snapshot):
        sid, status = snapshot["session_id"], snapshot["status"]
        self.plan = None
        self.reviews.clear()
        self.notice(snapshot)
        thread = snapshot.get("group_thread") or {}
        # 只有后端登记的插话才有 change_index，不能用本地发送次数猜测。
        for index, change in enumerate(snapshot.get("condition_changes", [])):
            if not self.pending or str(index) not in thread.get("received", {}):
                continue
            n, text = self.pending[0]
            target = dict(kind="condition", session_id=sid, change_index=index)
            if change.get("new_condition_text") == text and target not in self.targets.values():
                self.targets[n] = target
                self.pending.pop(0)
        current = thread.get("protocol") == 2
        cards = thread.get("cards", {}) if current else {}
        if not current and thread.get("cards") and not self.old_service:
            self.message("系统", "当前服务缺少公开发言接口，仅显示总答。请用新版 start-vita.cmd 重启服务。")
            self.old_service = True
        for key in (self.cards.keys() | self.held.keys()) - cards.keys():
            self._card(sid, key, cards, True)
        plan = snapshot.get("final_plan") or {}
        fold = not (self.paused or self.alerts or plan.get("exercise_stop") or plan.get("reply_source") == "safety"
                    or snapshot.get("safety_interrupted") or snapshot.get("pending_changes") or plan.get("unresolved_conflicts"))
        related = {ref for key, c in cards.items() for link in c.get("links", [])
                   if link.get("relation") in ("response", "revision", "conflict") for ref in (key, link.get("artifact"))}
        for key in cards:
            self._card(sid, key, cards, key in snapshot.get("superseded", []), fold and key not in related)
        self._changes()
        if status == "waiting_clarification":
            request = snapshot["pending_clarification"]
            questions = tuple(request["questions"])
            if questions != self.questions:
                self.questions = questions
                lines = [*questions, *request.get("default_assumptions", [])]
                if request.get("help"):
                    lines.insert(0, request["help"])
                if request.get("options"):
                    lines.append(" · ".join(request["options"]))
                lines.append("直接回答或输入 /skip 跳过。" if len(questions) == 1
                             else "用 | 分隔两题的回答，也可输入 /skip 跳过。")
                self.message("待你补充", "\n".join(lines))
        else:
            self.questions = ()
        if status in TERMINAL and not self.ended:
            self.ended = True
            if status == "failed":
                self.message("系统", "这一轮已停止，未交付最终结果。可以继续提问。" if not any(
                    c.get("interrupted") for c in cards.values()) else
                    "这轮处理意外中断。以上意见供回看，未发布新方案。可以从原问题继续。")
            else:
                self._finish(sid, snapshot["final_plan"], cards, current)
        if status == "completed":
            try:
                label, text = plan_text(snapshot)
            except (TypeError, ValueError, KeyError, AttributeError):
                label, text = "", "本轮计划信息不完整，暂不展示。"
            self.plan = date.today(), text
            if label and not self.plan_hint:
                print(f"输入 /plan 查看本轮逐日{label}。\n", file=self.out, flush=True)
                self.plan_hint = True

    def _finish(self, sid, plan, cards, current):
        source = plan.get("reply_source")
        author = {"coordinator": "VitaCouncil", "team_model": "VitaCouncil",
                  "safety": "安全提示", "checked_summary": "系统核对"}.get(source, "本轮结果")
        text = plain(plan["summary_markdown"])
        visible = [item.text for key, item in self.cards.items() if cards[key]["verification"] != "draft"]
        if current and source == "expert" and not visible:
            self.message("系统", "本轮没有可核对的公开原答，请勿沿用先前的候选建议。")
            return
        visible.extend(plain(alert) for alert in self.alerts)
        if source == "safety" and self.alerts:
            # 即时回执比最终快照先到。只去掉已经单独展示的完全相同的段落，保留新增提醒。
            known = {plain(alert) for alert in self.alerts}
            text = "\n\n".join(p for p in text.split("\n\n") if p.strip() not in known)
        if text and text not in visible:
            self.message(author, text, self.number(dict(kind="summary", session_id=sid)))
            visible.append(text)
        offer = plan.get("service_offer")
        if offer and not self.alerts:
            self.message(ROLES[offer["expert_id"]], offer["question"] + "\n" + " · ".join(
                [*offer["options"], offer["decline"]]))
        follow = plan.get("next_question") or {}
        ask = follow.get("question")
        if (ask and source not in ("safety", "coordinator") and not plan.get("exercise_stop")
                and not self.alerts and not any(plain(ask) in body for body in visible)):
            self.message("可继续补充", ask)
        if ask and follow.get("options") and not self.alerts and not plan.get("exercise_stop"):
            self.message("可直接回答或自行描述", " · ".join(follow["options"]))


class ChatClient:
    """使用网页相同的临时对话协议。没有个人工作区、跨会话记忆或模型密钥。"""

    def __init__(self, port=None, *, out=None, err=None, debug=False, interval=0.6, transport=None):
        self.port = configured_port() if port is None else port
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ChatError("端口应在 1 至 65535 之间。")
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}/api/",
                                 trust_env=False, follow_redirects=False, transport=transport,
                                 timeout=httpx.Timeout(15, connect=2))
        self.log = Transcript(out or sys.stdout)
        self.err = err or sys.stderr
        self.debug, self.interval = debug, interval
        self.session_id = None
        self.status = "idle"
        self.cancelled = False
        self.connected = False
        self.echo = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.http.close()

    def _request(self, path, body=None, *, stop=None):
        # 写入超时并不代表服务没收到消息，绝不重发。读取临时断开时只补读快照。
        for attempt in range(3):
            try:
                if stop is not None:
                    response = self.http.get(path, timeout=3)
                else:
                    response = self.http.get(path) if body is None else self.http.post(path, json=body)
                break
            except httpx.RequestError:
                if body is not None:
                    raise ChatError("没有收到回执，消息可能已送达。未自动重发，可用 /refresh 核对。") from None
                if attempt == 2 or not self.connected:
                    raise ChatError(f"连不上本机 {self.port} 端口，请检查 start-vita.cmd 和 --port。") from None
                delay = 0.35 * (attempt + 1)
                if stop is None:
                    time.sleep(delay)
                elif stop.wait(delay):
                    raise ChatError("已退出群聊。") from None
        if response.status_code == 409 and body is not None and self.session_id:
            self.poll()
            raise ChatError("讨论状态已改变，这条消息未发送。请根据最新回复重新输入。")
        if response.status_code == 404 and path.startswith("chat/") and self.session_id:
            if stop is None:
                self.status = "expired"
            raise Expired("会话不存在。请用 /new 另起话题。")
        if not response.is_success:
            tip = {404: "会话不存在。请用 /new 另起话题。", 422: "请检查消息长度、引用和回答格式。",
                   503: "本机服务尚未配置好。", 502: "本轮模型服务不可用。"}
            raise ChatError(tip.get(response.status_code, "本机服务未能处理请求，未自动重发。"))
        try:
            result = response.json()
            if isinstance(result, dict):
                return result
        except ValueError:
            pass
        raise ChatError("无法识别回复。请检查端口是否对应 VitaCouncil 3.2。")

    def connect(self):
        if not self.connected:
            info = self._request("workspace")
            if info.get("mode") == "custom":
                print("当前连接自定义服务。", file=self.err, flush=True)
            elif info.get("mode") != "live":
                raise ChatError("本机模型尚未就绪。请检查服务配置。")
            self.connected = True

    def _accept(self, data, *, new=False):
        sid = data.get("session_id")
        if (not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", sid)
                or not new and sid != self.session_id or data.get("status") not in ACTIVE | TERMINAL):
            raise ChatError("回执与本轮对话不符，未自动重发。")
        if new:
            self.log.reset_turn()
            self.cancelled = False
        self.session_id, self.status = sid, data["status"]

    def send(self, text: str, reply_to=None, *, as_condition=False):
        if self.status == "expired":
            raise ChatError("当前对话已过期，请用 /new 另起话题。")
        text = text.strip()
        if not text:
            raise ChatError("消息不能为空。")
        if self.status == "waiting_clarification" and not as_condition:
            if reply_to is not None:
                raise ChatError("请先回答问题或输入 /skip 跳过，再引用原消息。")
            return self.clarify(text)
        target = self.log.targets.get(reply_to) if isinstance(reply_to, int) else reply_to
        if reply_to is not None and (not target or target not in self.log.targets.values()):
            raise ChatError("找不到可引用的消息。请核对编号，或等补充处理后再试。")
        self.connect()
        interrupt = self.status == "running" or as_condition and self.status == "waiting_clarification"
        if self.session_id is None:
            path = "chat/start"
            body = {"profile": {"raw_text": text}, "mode": "dynamic", "use_memory": False}
        else:
            action = "condition" if interrupt else "follow-up"
            path = f"chat/{self.session_id}/{action}"
            body = {"new_condition_text" if interrupt else "text": text}
            if target:
                body["reply_to"] = target
        self.log.plan = None
        self.log.reviews.clear()
        ack = self._request(path, body)
        self._accept(ack, new=not interrupt)
        if interrupt:
            n = self.log.number()
            self.log.pending.append((n, text))
        else:
            n = self.log.number(dict(kind="question", session_id=self.session_id))
        if self.echo:
            note = f"回复 #{reply_to}" if isinstance(reply_to, int) else ""
            self.log.message("用户", text, n, note)
        elif interrupt:
            self.log.message("系统", f"已收到补充 #{n}。")
        self.log.notice(ack)
        if self.status != "running":
            self.poll()
        return ack

    def clarify(self, text=None):
        questions = self.log.questions
        if not questions:
            raise ChatError("当前没有待回答的问题。")
        answers = None
        if text is not None:
            values = [text] if len(questions) == 1 else re.split("[|｜]", text, maxsplit=1)
            answers = {q: a.strip() for q, a in zip(questions, values) if a.strip()}
            if not answers:
                raise ChatError("请填写回答或输入 /skip 跳过。")
        ack = self._request(f"chat/{self.session_id}/clarify", {"answers": answers, "skip": text is None})
        self._accept(ack)
        self.log.questions = ()
        if self.echo:
            self.log.message("用户", text or "跳过本轮澄清")
        self.log.notice(ack)
        if self.status != "running":
            self.poll()
        return ack

    def poll(self):
        if not self.session_id:
            raise ChatError("还没有对话，请先提问。")
        return self._snapshot(self._request(f"chat/{self.session_id}/snapshot"))

    def _snapshot(self, data):
        self._accept(data)
        first_end = not self.log.ended and self.status in TERMINAL
        try:
            self.log.render(data)
            if self.debug and first_end:
                print(json.dumps(debug_record(data), ensure_ascii=False), file=self.err, flush=True)
        except (KeyError, AttributeError, TypeError, ValueError):
            self.log.ended = False
            raise ChatError("本轮回复不完整，请用 /refresh 重新读取。") from None
        return data

    def wait(self, timeout=None):
        start = time.monotonic()
        while True:
            if timeout is not None and time.monotonic() - start >= timeout:
                raise TimeoutError("本轮仍在进行，已停止等待。未取消或重发请求。")
            snapshot = self.poll()
            if self.status != "running":
                return snapshot
            delay = self.interval
            if timeout is not None:
                left = timeout - (time.monotonic() - start)
                delay = max(0, min(delay, left))
            time.sleep(delay)

    def show_plan(self):
        if self.status in ACTIVE:
            return self.log.message("系统", "本轮还未结束，请等核对完成后再查看。")
        if self.status != "completed" or not self.log.plan:
            return self.log.message("系统", "本轮没有可查看的已发布计划。")
        stamp, text = self.log.plan
        if stamp != date.today():
            text = "日期已变，请用 /refresh 核对当前计划。"
        self.log.message("本轮计划", text)

    def show_reviews(self):
        if self.status in ("expired", "failed"):
            return self.log.message("系统", "本轮已失效，不能沿用复核记录。")
        self.log.show_reviews()

    def cancel(self):
        if self.status not in ACTIVE:
            raise ChatError("当前没有进行中的讨论。")
        snapshot = self._snapshot(self._request(f"chat/{self.session_id}/cancel", {}))
        self.cancelled = self.status == "failed"
        return snapshot

    def new_topic(self):
        if self.status in ACTIVE:
            self.cancel()
        self.log.reset_turn()
        self.log.targets.clear()
        self.session_id = None
        self.status = "idle"
        self.log.message("系统", "已开启新话题。")


def command(chat, line, interactive, timeout=None, *, unseen_question=False):
    """管道按行串行追问。显式插话、取消等控制命令不等待上一轮。"""
    words = line.split(maxsplit=1)
    name = words[0].lower()
    value = words[1] if len(words) > 1 else ""
    if name in ("/quit", "/exit"):
        if not interactive and chat.status == "running":
            chat.wait(timeout)
        if chat.status in ACTIVE:
            chat.cancel()
        return False
    if name == "/help":
        print(HELP, file=chat.log.out, flush=True)
    elif name in ("/plan", "/reviews"):
        if not interactive and chat.status == "running":
            chat.wait(timeout)
        if name == "/plan":
            chat.show_plan()
        else:
            chat.show_reviews()
    elif name == "/refresh":
        chat.poll()
    elif name == "/wait":
        chat.wait(timeout)
    elif name == "/cancel":
        chat.cancel()
    elif name == "/new":
        chat.new_topic()
    elif name == "/interrupt":
        if chat.status not in ACTIVE:
            raise ChatError("当前没有进行中的讨论，可以直接输入问题。")
        chat.send(value, as_condition=True)
    else:
        if not interactive and chat.status == "running":
            chat.wait(timeout)
        if name == "/skip":
            chat.clarify()
        elif name == "/reply":
            ref = re.fullmatch(r"#?([0-9]{1,9})\s+(.+)", value)
            if not ref:
                raise ChatError("请用 /reply 2 内容 引用消息 #2。")
            chat.send(ref[2], reply_to=int(ref[1]), as_condition=unseen_question)
        elif name.startswith("/"):
            raise ChatError("不认识这条命令。输入 /help 查看用法。")
        else:
            chat.send(line, as_condition=unseen_question)
    return True


def _editing_line(out):
    """只看光标是否离开行首，不截获按键，也不替换 Windows 原生输入法和行编辑。"""
    if sys.platform != "win32" or out is not sys.stdout:
        return False
    import ctypes
    import msvcrt

    try:
        # CONSOLE_SCREEN_BUFFER_INFO 的首两项为缓冲区尺寸和光标位置，各有 X/Y 两个 SHORT。
        info = (ctypes.c_short * 11)()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(out.fileno()))
        return bool(ctypes.windll.kernel32.GetConsoleScreenBufferInfo(handle, info) and info[2] > 0)
    except (OSError, ValueError):
        return False


def _urgent(snapshot):
    """正在编辑时，停用、风险和撤回不能等到下一次回车。"""
    cards = (snapshot.get("group_thread") or {}).get("cards", {})
    return (snapshot.get("immediate_alerts") or snapshot.get("activity_paused") or snapshot.get("superseded")
            or snapshot.get("status") == "failed" or (snapshot.get("final_plan") or {}).get("exercise_stop")
            or (snapshot.get("final_plan") or {}).get("reply_source") == "safety"
            or any(c.get("urgent_notice") or c.get("verification") in ("withheld", "partial")
                   for c in cards.values()))


def run(chat, stdin, *, interactive=False, timeout=None):
    """在主线程保留终端原生输入法和行编辑，后台只补读本轮快照。"""
    console = stdin.isatty() and chat.log.out.isatty()
    interactive = interactive or stdin.isatty()
    stop, lock = threading.Event(), threading.Lock()
    suspended = False
    generation = 0
    deferred = None

    def prompt():
        if console and chat.status != "running":
            number = "" if chat.log.questions else f" #{chat.log.next_number}"
            print(f"[用户]{number}", file=chat.log.out, flush=True)

    def watch():
        nonlocal suspended, deferred
        while not stop.wait(chat.interval):
            with lock:
                if chat.status != "running" or stop.is_set() or suspended:
                    continue
                if deferred and deferred.get("status") != "running":
                    continue
                sid, start = chat.session_id, generation
            # HTTP 补读不能占住输入锁。若期间有插话、取消或换题，丢弃迟到的旧快照。
            try:
                data = chat._request(f"chat/{sid}/snapshot", stop=stop)
                with lock:
                    if stop.is_set() or start != generation or chat.status != "running":
                        continue
                    if console and _editing_line(chat.log.out) and not _urgent(data):
                        deferred = data
                        continue
                    deferred = None
                    chat._snapshot(data)
                    prompt()
            except ChatError as exc:
                with lock:
                    if stop.is_set() or start != generation:
                        continue
                    suspended = True
                    if isinstance(exc, Expired):
                        chat.status = "expired"
                    tip = "" if chat.status == "expired" else " 用 /refresh 恢复读取。"
                    print(f"{exc}{tip}", file=chat.err, flush=True)

    def flush_pending():
        nonlocal deferred
        if deferred:
            data, deferred = deferred, None
            chat._snapshot(data)

    def finish_watch():
        if stop.is_set():
            return
        stop.set()
        if watcher.is_alive():
            watcher.join(timeout=3.5)

    watcher = threading.Thread(target=watch, daemon=True)
    if interactive:
        chat.connect()
        if stdin.isatty():
            print("VitaCouncil 3.2 · 临时群聊，可随时插话。输入 /help 查看用法，/quit 退出。",
                  file=chat.log.out, flush=True)
        prompt()
        watcher.start()
    try:
        for line in stdin:
            line = line.lstrip("\ufeff").strip()
            with lock:
                try:
                    generation += 1
                    # 用户敲字时到达的澄清还未读过。这条输入仍是插话，不能充当对新问题的答案。
                    delayed_status = deferred.get("status") if deferred else None
                    flush_pending()
                    if not line:
                        prompt()
                        continue
                    # 上轮在编辑期间结束时，没有预先印出下一条消息的编号，按到达顺序补上追问。
                    chat.echo = not console or delayed_status in TERMINAL
                    if not command(chat, line, interactive, timeout,
                                   unseen_question=delayed_status == "waiting_clarification"):
                        break
                    suspended = False
                except (ChatError, TimeoutError) as exc:
                    if not stdin.isatty() or line.lower() in ("/quit", "/exit"):
                        raise
                    print(str(exc), file=chat.err, flush=True)
                prompt()
        else:
            finish_watch()
            flush_pending()
            if chat.status == "running":
                chat.wait(timeout)
            if chat.status == "waiting_clarification":
                print("输入结束，仍有待答问题。未自动跳过。", file=chat.err, flush=True)
                return 2
        return int(chat.status == "expired" or chat.status == "failed" and not chat.cancelled)
    except KeyboardInterrupt:
        with lock:
            if chat.status in ACTIVE:
                chat.cancel()
        return 130
    finally:
        finish_watch()


def main(argv=None):
    parser = argparse.ArgumentParser(description="在终端访问本机正在运行的 VitaCouncil 3.2 群聊。",
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=HELP)
    parser.add_argument("--port", type=int, help="回环端口（默认取 model.toml）")
    parser.add_argument("--debug", action="store_true", help="在标准错误流显示调度、工具、证据状态和用量")
    parser.add_argument("--interactive", action="store_true", help="管道也实时刷新，每行立即发送。默认管道逐轮等待")
    parser.add_argument("--wait-timeout", type=int, help="管道或 /wait 每轮的轮询时限（秒），默认等到结束或澄清")
    args = parser.parse_args(argv)
    if args.wait_timeout is not None and args.wait_timeout <= 0:
        parser.error("--wait-timeout 须为正整数")
    try:
        with ChatClient(args.port, debug=args.debug) as chat:
            return run(chat, sys.stdin, interactive=args.interactive, timeout=args.wait_timeout)
    except TimeoutError as exc:
        print(exc, file=sys.stderr)
        return 124
    except BrokenPipeError:
        return 1
    except ChatError as exc:
        print(exc, file=sys.stderr)
        return 1
    except UnicodeError:
        print("请使用 UTF-8 编码的输入。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
