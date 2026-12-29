"""Narrow deterministic emergency signals shared by both risk entry points."""

from __future__ import annotations

import json
import re
from pathlib import Path


SAFETY_FILE = Path(__file__).resolve().parents[1] / "data" / "medical" / "consultation_safety.json"
_IMMEDIATE_RULE_IDS = frozenset({"chest_emergency", "airway_emergency", "acute_abdominal", "abdominal_bleeding",
                                 "sudden_neurological_emergency"})
_FAMILY_REFERENCE = re.compile(
    r"爸爸|父亲|妈妈|母亲|爸妈|父母|家父|家母|爷爷|奶奶|外公|外婆|"
    r"哥哥|姐姐|弟弟|妹妹|兄弟姐妹|丈夫|妻子|老公|老婆|配偶|伴侣|"
    r"儿子|女儿|孩子|家属|家人|亲属|亲戚|朋友|同事|室友|(?<=[我咱俺])(?:爸|妈|哥|弟|姐|妹)"
)

_SELF = re.compile(r"我|本人")
# “喘不过气 / 透不过气”中的“不”既不转折也不否定后文；其他“不过”仍分开处理主体。
_CONTRAST = r"但是|(?<![喘透])不过|不过(?!气)|可是|然而"
_NEGATION = re.compile(r"没有|并无|不伴|否认|未见|不再|不是|并非|无|(?<![喘透])不|不(?!过气)")
_HISTORICAL = re.compile(r"去年|前年|以前|之前|过去|曾经|上次|上个月|上周|儿时|\d+年前")
_RECOVERED = re.compile(r"(?:已经|已|现已)(?:完全|彻底)?(?:恢复|痊愈)|(?:完全|彻底)(?:恢复|痊愈)|(?:恢复|痊愈)了|(?:已经|已)?(?:完全|彻底)好了|目前无症状")
_CHEST = r"(?:胸(?:部|口|前)?|心口).{0,8}(?:疼|痛|紧|压迫|压着|压住|勒|箍|束紧|紧缩|收紧|闷|憋|胀|堵|不适|不舒服)"
_ONGOING = r"一直|持续|不缓解|不消退|还在|没好|没缓解|仍不舒服|仍然不适"
_BREATH = r"呼吸困难|喘不过气|喘不上气|无法呼吸|吸不进(?:去|来)?气|呼吸不上来"
_ASSOCIATED = _BREATH + r"|气短|出冷汗|冷汗|恶心|头晕"
# 只在规则匹配的临时副本上统一语序。不要把“不过来”切成转折，
# 也不把症状本身的“不”当成否定。原始引文、来源和用户档案保持不变。
_INVERTED_BREATH = re.compile(
    r"(?:一口|这口|口)?气(?:儿)?(?:也|都|就|快|总是|完全|一直|怎么也|怎么都|根本){0,3}"
    r"(?:喘|透|吸|接|换)不(?:上(?:来)?|过来|进(?:去|来))")
_SHORT_BREATH = re.compile(r"(?:喘|透)不(?:过来|上来|过|上)(?:一口)?气|喘(?:不动|不了)气")
_SUDDEN = r"突(?:然|发)|一下子|忽然|刚刚|刚才|猛地|冷不丁|这会儿|现在|此刻|刚开始"
_ON_ONE_SIDE = (r"(?:(?:左|右|一|半)(?:侧|边|只|条)?(?:的)?(?:手臂|胳膊|膀子|手脚|肢体|身子|手|脚|腿)|"
                r"(?:半边|一侧)(?:身体|身子|脸)?|一边身体)")
_WEAK = r"抬不(?:起|动)|举不(?:起|动)|使不上(?:力|劲)|无力|没(?:了)?(?:力|劲|知觉)|动不了|麻木|发麻|不听使唤"
_LINK = r"(?:(?:" + _SUDDEN + r")|有点|有些|好像|变得|都|就|也|很|开始|有|完全|怎么也|几乎|连|往一边){0,4}"
_LATERAL_DEFICIT = _ON_ONE_SIDE + _LINK + "(?:" + _WEAK + ")"
_FACE_DEFICIT = r"(?:口角|嘴(?:巴|角)?|脸)" + _LINK + r"(?:歪(?:斜|了|到一边|向一边)?|耷拉|下垂)"
_SPEECH_DEFICIT = (r"(?:说话|讲话|言语|口齿|吐字|说起话来|发音)" + _LINK +
                   r"(?:含糊|含混|不清(?:楚|晰)?|说不清|说不利索|很困难)|"
                   r"(?:说|讲)不出(?:来)?话|(?:说|讲)不清楚话|话(?:也|都)?(?:讲|说)不(?:清楚|清了|出来)")
_HYPOTHETICAL = re.compile(r"(?:如果|假如|要是|假设|万一|科普|比如|演习|练习题|例句|模拟题|怎样识别)")


def _neurological_emergency(text):
    """急性神经功能改变仅用于优先求助。不同主体、否定陈述和历史症状不能凑成一次发作。"""
    if _HYPOTHETICAL.search(text):
        return False
    flags = sum(_positive(pattern, text) for pattern in (_LATERAL_DEFICIT, _FACE_DEFICIT, _SPEECH_DEFICIT))
    return bool(flags and (flags >= 2 or _positive(_SUDDEN, text)))
_EXERTION = r"活动|运动|步行|走路|跑步|快走|慢跑|上楼|爬楼|健身|训练|锻炼|用力|劳累"
_REST = r"休息|歇|停下|坐下"
_RELIEF = r"缓解|好转|减轻|消失|舒服|没事|松开"


def _positive(pattern: str, text: str) -> bool:
    for match in re.finditer(pattern, text):
        prefix = re.split(rf"[，,。；;！？\n]|{_CONTRAST}", text[:match.start()])[-1]
        if prefix.rstrip().endswith("没"):
            continue
        negations = list(re.finditer(_NEGATION, prefix))
        if negations:
            tail = prefix[negations[-1].end():]
            if len(tail) <= 14 and not re.search(r"(?:但|有|出现|发生|感到|感觉)", tail):
                continue
        return True
    return False


def _clauses(raw: str):
    raw = _SHORT_BREATH.sub("喘不过气", _INVERTED_BREATH.sub("喘不过气", raw))
    subject, historical, context = "self", False, ""
    complete = []
    for match in re.finditer(r"([^，,。；;！？\n]+)([，,。；;！？\n]?)", raw):
        clause = match.group(1).strip()
        for part in re.split(rf"{_CONTRAST}|(?<!不)但", clause):
            family = [m for m in _FAMILY_REFERENCE.finditer(part)
                      if not (re.search(r"(?:跟|和|对|向|给|让)$", part[:m.start()])
                              and re.match(r"(?:说|讲|通话|打电话|求助|帮忙|联系|打急救)", part[m.end():]))]
            own = list(_SELF.finditer(part))
            if family or own:
                next_subject = "family" if family and (not own or family[-1].start() > own[-1].start()) else "self"
                if next_subject != subject:
                    if context:
                        complete.append((context, subject))
                    context, historical = "", False
                subject = next_subject
            if _HISTORICAL.search(part):
                historical, context = True, ""
            elif historical and re.search(r"现在|这会儿|此刻|目前|刚刚|突然又", part):
                historical = False
            if _RECOVERED.search(part) and not _neurological_emergency(context + "，" + part):
                context = ""
            elif part and not historical:
                context = context + "，" + part if context else part
        if not match.group(2) or match.group(2) in "。！？\n":
            if context:
                complete.append((context, subject))
            subject, historical, context = "self", False, ""
    yield from complete


def _rest_relief(text: str) -> bool:
    for action in re.finditer(_REST, text):
        following = text[action.end():action.end() + 18]
        if re.search(r"(?:不|没(?:有)?|未)(?:能|见|有|再)?(?:缓解|好转|减轻|消失|舒服|松开)", following):
            continue
        if re.search(_RELIEF, following):
            return True
    return False


def resolve_safety_alerts(alerts: list[str]) -> dict[str, dict]:
    """Resolve only emitted reminders, preserving their original subject prefix."""
    if not alerts:
        return {}
    rules = json.loads(SAFETY_FILE.read_text(encoding="utf-8"))["rules"]
    by_message = {prefix + rule["message"]: rule for rule in rules
                  for prefix in ("", "你提到的家人或他人：")}
    return {alert: by_message[alert] for alert in alerts if alert in by_message}


def is_immediate_alert(rule_id: str) -> bool:
    """Whether an established reminder requires immediate emergency assistance."""
    return rule_id in _IMMEDIATE_RULE_IDS


def safety_alerts(raw_text: str, state: dict | None = None) -> list[str]:
    """Return a small set of acute red-flag reminders, never a diagnosis or full triage."""
    guidance = json.loads(SAFETY_FILE.read_text(encoding="utf-8"))
    messages = {rule["rule_id"]: rule["message"] for rule in guidance["rules"]}
    alerts: list[str] = []
    for text, subject in _clauses(raw_text):
        selected = []
        if _neurological_emergency(text):
            selected.append("sudden_neurological_emergency")
        if _positive(_CHEST, text):
            if _positive(_ONGOING, text) or _positive(_ASSOCIATED, text):
                selected.append("chest_emergency")
            elif _positive(_EXERTION, text) and _rest_relief(text):
                selected.append("exertional_chest_review")
        if _positive(r"吐血|呕血|黑便|咖啡渣样.{0,4}(?:呕吐|吐)", text):
            selected.append("abdominal_bleeding")
        if _positive(_BREATH + r"|舌头.{0,3}(?:肿|肿胀)|喉咙.{0,3}(?:肿|肿胀)|意识不清|昏迷|失去意识", text):
            selected.append("airway_emergency")
        if _positive(r"(?:膝|脚踝|踝|扭伤)", text) and _positive(r"不能承重|无法负重|不能走|无法走|严重肿胀|变形", text):
            selected.append("joint_urgent")
        for rule_id in selected:
            message = ("你提到的家人或他人：" if subject == "family" else "") + messages[rule_id]
            if message not in alerts:
                alerts.append(message)
    # Keep only high-risk chest symptoms from previously recorded current context.
    states = state.get("health_states", {}) if isinstance(state, dict) else {}
    if isinstance(states, dict):
        for item in states.values():
            if not isinstance(item, dict) or item.get("subject", "self") != "self":
                continue
            if item.get("status") in {"resolved", "recovered", "cleared", "historical", "inactive", "absent"}:
                continue
            quote = item.get("quote")
            if isinstance(quote, str) and _positive(_CHEST, quote) and (
                    _positive(_ONGOING, quote) or _positive(_ASSOCIATED, quote)):
                message = messages["chest_emergency"]
                if message not in alerts:
                    alerts.append(message)
    return alerts
