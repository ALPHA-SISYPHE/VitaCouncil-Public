"""逐项合并明确的报告协议，原消息与模型可用的当前资料分开保存。"""
from __future__ import annotations

import re
from dataclasses import replace
from math import isfinite
from unicodedata import normalize

from core.schemas import LabMetric, UserHealthProfile
from tools.report_text import is_report_correction, parse_confirmed_row, report_changes, without_report_rows

_FIELDS = ("name", "date", "value", "unit", "reference")


def _label(name):
    return "".join(normalize("NFKC", name).casefold().split())


def _key(row):
    return _label(row["name"]), row["date"]


def _values(row):
    return tuple(row[k] for k in _FIELDS)


def _merge(rows, text, touched):
    # 只从原话取整行。任何无法对应五字段的片段都不能替代结果。
    originals = {_values(record): line.strip() for line in text.splitlines()
                 if (record := parse_confirmed_row(line.strip()))}
    for item in report_changes(text):
        key = _key(item)
        if item["action"] != "add":
            old = (_label(item["original_name"]), item["original_date"]) if item["original_name"] else key
            if old in rows:
                touched.add(old[0])
                if old != key or item["action"] == "withdraw":
                    del rows[old]
        if item["action"] != "withdraw" and (line := originals.get(_values(item))):
            # 同一项目同一天原位更正，避免改变无关条目的来源索引。
            rows[key] = (item, line)
            touched.add(key[0])


def _labs(existing, rows, touched):
    latest = {}
    for (name, day), (row, _) in rows.items():
        if name in touched and (name not in latest or day >= latest[name]["date"]):
            latest[name] = row
    replacements = {}
    for name, row in latest.items():
        if not row["unit"] or "_" in row["value"]:
            continue
        try:
            value = float(row["value"])
        except ValueError:
            continue
        if isfinite(value):
            replacements[name] = LabMetric(name=row["name"], value=value, unit=row["unit"],
                                            reference_range=row["reference"] or None)
    result = []
    for lab in existing:
        name = _label(lab.name)
        if name not in touched:
            result.append(lab)
        elif name in replacements:
            result.append(replacements.pop(name))
    return [*result, *replacements.values()]


def apply_report(profile: UserHealthProfile, text: str) -> UserHealthProfile:
    """数值表只收最新的有单位单值。保留同一项目的其他日期和非报告条件。"""
    if not report_changes(text):
        return profile
    rows, other, touched = {}, [], set()
    for item in profile.constraints:
        if prior := parse_confirmed_row(item):
            rows[_key(prior)] = (prior, item)
        elif item == text:
            # 运行中补充的消息会作为完整条件传入，须保留报告旁的独立要求。
            if text != profile.raw_text and (note := without_report_rows(text)):
                other.append(note)
        elif report_changes(item):
            # 兼容旧版把整个报告块连同其他文字作为一条约束的情况。
            _merge(rows, item, touched)
            if note := without_report_rows(item):
                other.append(note)
        else:
            other.append(item)
    _merge(rows, text, touched)
    constraints = [*other, *(source for _, source in rows.values())]
    # 运行中插话不改写首条 raw_text。撤回最后一项时保留无数值的撤回凭据，
    # 使模型输入可以区分“已全撤回”和“尚未整理过的单次原话”。
    if not rows and any(row["action"] != "withdraw" for row in report_changes(profile.raw_text)):
        for line in text.splitlines():
            withdrawal = "体检报告（撤回）\n" + line.strip()
            if report_changes(withdrawal):
                constraints.append(withdrawal)
    return profile.model_copy(update={
        "labs": _labs(profile.labs, rows, touched),
        "constraints": list(dict.fromkeys(constraints)),
    })


def model_profile(profile: UserHealthProfile) -> UserHealthProfile:
    """只投影模型本轮可使用的用户资料。公开画像、会话历史与证据均不改写。"""
    # 只有本轮服务端核准的旧读数位置不可再作引文，当前消息原件仍保存在会话中。
    span = (profile.model_extra or {}).get("withdrawn_lab_span")
    if (isinstance(span, list) and len(span) == 2 and all(type(i) is int for i in span)
            and 0 <= span[0] < span[1] <= len(profile.raw_text)
            and _READING.match(profile.raw_text, *span)):
        text = profile.raw_text[:span[0]] + "（已撤回的读数）" + profile.raw_text[span[1]:]
        profile = profile.model_copy(update={"raw_text": text})
        profile.model_extra.pop("withdrawn_lab_span")
    incoming = report_changes(profile.raw_text)
    if not incoming:
        return profile
    stored = {line: row for line in profile.constraints if (row := parse_confirmed_row(line))}
    withdrawn = [line for line in profile.constraints if is_report_correction(line)]
    if not stored and not withdrawn:
        return profile
    active = {_values(row) for row in stored.values()}
    if all(row["action"] == "withdraw" or _values(row) in active for row in incoming):
        return profile
    # 工作中的更正会留下合法约束行，但首次原话仍须能在历史界面回看。
    current = without_report_rows(profile.raw_text) or "\n".join(stored) or withdrawn[-1]
    projected = profile.model_copy(update={"raw_text": current})
    if projected.model_extra:
        # 旧入口抽取凭据可能含旧报告短引。真正的检查工具仍从原始画像执行。
        for name in ("entry_provenance", "entry_evidence", "continued_user_inputs"):
            projected.model_extra.pop(name, None)
    return projected


def effective_report_rows(profile: UserHealthProfile) -> list[dict[str, str]]:
    """同一套行合并逻辑供就诊摘要和观测核对使用，也兼容独立专家的原始输入。"""
    rows = {_key(row): (row, line) for line in profile.constraints if (row := parse_confirmed_row(line))}
    current = model_profile(profile)
    if report_changes(current.raw_text):
        _merge(rows, current.raw_text, set())
    return [{key: row[key] for key in _FIELDS} for row, _ in rows.values()]


def relevant_history(history, incoming: str):
    """保留原始会话。替换报告时，仅让仍有效的报告来源重新进入专家模型。"""
    items = [row for row in history if isinstance(row, dict) and row.get("role") in {"user", "assistant"}
             and isinstance(row.get("content"), str)]
    reports = []
    values = {}
    cutoff = -1
    for index, message in enumerate([*items, {"role": "user", "content": incoming}]):
        if message["role"] != "user":
            continue
        changes = report_changes(message["content"])
        if changes and index < len(items):
            reports.append(index)
        for row in changes:
            key = _key(row)
            # A repeated same-day row with changed content also supersedes the
            # old reading, even if a fresh attachment used the normal add form.
            if row["action"] != "add" or (key in values and values[key] != _values(row)):
                cutoff = index
            if row["action"] != "withdraw":
                values[key] = _values(row)
    # 群聊的早期报告行可能已被移除。无法确认助手旧答复所依据的版本时不再转发。
    first = min(reports, default=0)
    result = []
    for i, row in enumerate(items):
        if row["role"] == "assistant":
            if i < first or i >= cutoff:
                result.append(row)
        elif content := without_report_rows(row["content"]):
            result.append(dict(row, content=content))
    return result


def report_follow_up(context, text, previous=None):
    history = tuple(relevant_history(context.history, text))
    updates = report_changes(text)
    if not updates:
        return replace(context, history=history)
    if previous:
        # 普通续问已经去掉了逐行报告。相隔数轮后重新上传同日项目时，仍须和有效原件核对。
        current = {_key(row): _values(row) for row in effective_report_rows(previous)}
        if any(row["action"] == "add" and _key(row) in current
               and current[_key(row)] != _values(row) for row in updates):
            history = tuple(m for m in history if m["role"] != "assistant")
    # 新资料需要重新核验。保留旧餐单作为可复算输入，训练按最新风险重新审查。
    return replace(context, history=history, can_focus=False,
                   published={k: v for k, v in context.published.items()
                              if k not in {"risk", "risk_sources", "recent_dialogue"}})


# 语义由入口判断。模型漏报更正时，还可以核对单独一小句中逐字否认的
# 数字。要求数字边界完整，不把反问、单位不同的开销或部分小数当作撤回。
_READING = re.compile(r"(?<![\d.+-])\d+(?:\.\d+)?(?![\d.])")
_DENIAL = re.compile(r"(?:^|[，,。；;！!\n])\s*不是\s*(\d+(?:\.\d+)?)\s*"
                     r"([a-zA-Zμµ/%]+)?(?=\s*(?:$|[，,。；;！!\n]))")


def carried_history(context, parent):
    """原更正留在原轮。它提到的旧数字和当时依赖它的说明都不能重新成为可用资料。"""
    hint = parent.entry_profile.get("lab_correction")
    if not hint or hint["action"] == "uncertain":
        return context
    value = hint["previous_value"]
    history = []
    for row in context.history:
        text = row["content"]
        if row["role"] == "user" and text == parent.profile.raw_text:
            text = model_profile(parent.profile).raw_text
        elif row["role"] == "assistant" and any(float(m[0]) == value for m in _READING.finditer(text)):
            continue
        history.append(dict(row, content=text))
    return replace(context, history=tuple(history))


def _lab_id(name):
    from tools.health_report import lab_domain
    return lab_domain(name) or _label(name)


def _correction_targets(profile, entry, incoming):
    """入口只能指出旧记录，不能凭空给一条数值指定项目或单位。"""
    hint = entry.get("lab_correction")
    raw = profile.raw_text
    if hint:
        value, action = hint["previous_value"], hint["action"]
    else:
        matches = list(_DENIAL.finditer(raw))
        if len(matches) != 1:
            return
        match, = matches
        value, action = float(match[1]), "correct"
        before, after = raw[:match.start()].strip(), raw[match.end():].strip()
        pair = (re.search(r"(?:^|[，,。；;！!\n])\s*是\s*\d+(?:\.\d+)?$", before)
                or re.match(r"[，,]\s*是\s*\d+(?:\.\d+)?(?=$|[，,。；;！!])", after))
        scope = entry.get("team_scope") or {}
        if scope.get("safety") == "screened" and "risk_auditor" not in scope.get("roles", ()):
            return
        # 只有孤立的改口数值对，或已有健康语义及项目归属时才能核对旧值。
        if not pair and (scope.get("safety") not in {"required", "unknown"} or
                         before and not any(lab.name in raw for lab in profile.labs if lab.value == value)):
            return

    names = [lab.name for lab in profile.labs if lab.value == value]
    # 部分输入未进 labs，但经工具核验后有可追溯的本人原话。
    for row in (profile.model_extra or {}).get("continued_user_inputs", ()):
        if (row["quote"] in profile.constraints and row["domain"] not in map(_lab_id, names)
                and [float(m[0]) for m in _READING.finditer(row["quote"])] == [value]):
            names.append(row["domain"])
    if not names:
        return
    if not hint:
        if match[2]:
            units = {_label(x.unit) for x in profile.labs if x.value == value}
            if _label(match[2]) not in units:
                return
        elif (value in (profile.age, profile.height_cm, profile.weight_kg, profile.daily_budget_rmb)
              and not any(n in raw for n in names)):
            return names, value, "uncertain"
    if len(names) != 1:
        # 多个项目数值恰好相同。模型选中的项目也必须能在本轮原话中消歧。
        explicit = [n for n in names if n in raw or any(x.name == n for x in incoming)]
        if len(explicit) != 1 or hint and hint["name"] != explicit[0]:
            return names, value, "uncertain"
        names = explicit
    dates = {row["date"] for row in effective_report_rows(profile)
             if row["name"] in names and _READING.fullmatch(row["value"]) and float(row["value"]) == value}
    return names, value, "uncertain" if len(dates) > 1 else action


def _reading_end(text, end, units):
    # 本轮只给新值时，紧跟在旧值后面的原单位也不能被工具借用。
    for unit in units:
        if suffix := re.match(r"\s*" + re.escape(unit) + r"(?![a-zA-Z])", text[end:], re.I):
            return end + suffix.end()
    return end


def _source_spans(text, name, value, units, quotes):
    """定位用户原话中的结果，不覆盖同一句里的预算、另一项目、症状或限制。"""
    for match in _READING.finditer(text):
        if float(match[0]) != value:
            continue
        before = text[:match.start()]
        label = before.rfind(name)
        if label >= 0 and not re.search(r"[，,。；;\n\d]", before[label + len(name):]):
            yield match.start(), _reading_end(text, match.end(), units)
        elif any(q in text and text.index(q) <= match.start() < text.index(q) + len(q) for q in quotes):
            yield match.start(), _reading_end(text, match.end(), units)


def _corrected_history(context, name, value, units, quotes):
    history, first = [], None
    for i, row in enumerate(context.history):
        text = row["content"]
        if row["role"] == "user":
            spans = list(_source_spans(text, name, value, units, quotes))
            if spans and first is None:
                first = i
            for start, end in reversed(spans):
                text = text[:start] + "（原值已撤回）" + text[end:]
        history.append(dict(row, content=text))
    # 助手的结论不一定重复原数字，没有逐句凭据时不能安全拆分。
    history = [row for i, row in enumerate(history) if row["role"] == "user" or i < (first or 0)]
    published = dict(context.published)
    published.pop("question", None)
    published.pop("recent_dialogue", None)
    sources, risk = published.pop("risk_sources", {}), published.pop("risk", {})
    # 保留可溯源至其他独立判断的安全限制，其余交给本轮重新核验。
    kept = {key: [line for line, domains in zip(values, sources.get(key, ()))
                  if set(domains) - {_lab_id(name)}] for key, values in risk.items()}
    if any(kept.values()):
        published["risk"] = kept
    return replace(context, history=tuple(history), can_focus=False, published=published)


def _remaining_notes(text, name, value, units, quotes):
    """原文仅拆为连续片段，绝不把两个片段拼成一条新证据。"""
    if text in quotes:
        return []
    spans = list(_source_spans(text, name, value, units, quotes))
    if not spans:
        return [text]
    parts, last = [], 0
    for start, end in spans:
        label = text.rfind(name, last, start)
        if label < 0:
            label = start
        if before := text[last:label].strip(" ，,。；;\n"):
            parts.append(before)
        last = end
    if after := text[last:].strip(" ，,。；;\n"):
        parts.append(after)
    return parts


def _withdraw_measurement(state, name, value):
    profile = state.profile
    labs = [lab for lab in profile.labs if not (lab.name == name and lab.value == value)]
    carried = (profile.model_extra or {}).get("continued_user_inputs", ())
    quotes = {row["quote"] for row in carried if row["domain"] == _lab_id(name)
              and any(float(m[0]) == value for m in _READING.finditer(row["quote"]))}
    units = [lab.unit for lab in profile.labs if lab.name == name and lab.value == value]
    notes = []
    for line in profile.constraints:
        if row := parse_confirmed_row(line):
            if (row["name"] == name and _READING.fullmatch(row["value"])
                    and float(row["value"]) == value):
                continue
            notes.append(line)
        else:
            notes.extend(_remaining_notes(line, name, value, units, quotes))
    profile = profile.model_copy(update={"labs": labs, "constraints": notes})
    mentions = [m for m in _READING.finditer(profile.raw_text) if float(m[0]) == value]
    spans = [m.span() for m in mentions]
    if len(spans) > 1:
        spans = [m.span(1) for m in _DENIAL.finditer(profile.raw_text) if float(m[1]) == value]
    if len(spans) == 1:
        start, end = spans[0]
        end = _reading_end(profile.raw_text, end, units)
        profile = profile.model_copy(update={"withdrawn_lab_span": [start, end]})
    if carried:
        profile.model_extra.pop("continued_user_inputs", None)
        if retained := [row for row in carried if row["quote"] in notes]:
            profile.model_extra["continued_user_inputs"] = retained
    state.profile_manager.profile = profile
    state.follow_up = _corrected_history(state.follow_up, name, value, units, quotes)


def _filter_conflicting_facts(state, confirmed, target):
    """原话里同时有新旧值。抽取碰巧复述旧值，也不能把它当作新资料再次写回。"""
    names, value, action = target
    ids = {_lab_id(name) for name in names}
    for path in ("labs", "constraints"):
        if not (confirmed and path in confirmed):
            continue
        if path == "labs":
            valid = [item for item in confirmed[path] if _lab_id(item.name) not in ids
                     or action == "correct" and item.value != value]
        else:
            units = [lab.unit for lab in state.profile.labs if lab.name in names and lab.value == value]
            valid = list(confirmed[path])
            for name in names:
                valid = [part for text in valid for part in _remaining_notes(text, name, value, units, ())]
            valid = [text for text in valid if not any(float(m[1]) == value for m in _DENIAL.finditer(text))]
        if valid == confirmed[path]:
            continue
        # 整条入口证据指向原数组，不能用它为过滤后的数组背书。保留项由专家按新下标复核。
        state.evidences[:] = [e for e in state.evidences if e.evidence_id != "ev_entry_profile_" + path]
        if valid:
            confirmed[path] = valid
        else:
            confirmed.pop(path)
            state.entry_profile["accepted"] = [p for p in state.entry_profile.get("accepted", ()) if p != path]


def reconcile_follow_up(state, confirmed):
    """入口完成后、专家看见资料前，撤销唯一可信的旧来源。新值仍只走原有入表核验。"""
    profile, entry = state.profile, state.entry_profile
    updates = report_changes(profile.raw_text)
    pending = entry.pop("pending_labs", [])
    target = None if updates else _correction_targets(profile, entry, (confirmed or {}).get("labs", ()))
    if not (pending or target):
        return
    if target:
        names, value, action = target
        entry["requires_safety_review"] = True
        entry.pop("follow_up_focus", None)
        entry.pop("direct_reply", None)
        _filter_conflicting_facts(state, confirmed, target)
        if action == "uncertain":
            entry.pop("lab_correction", None)
        else:
            name, = names
            entry["lab_correction"] = dict(name=name, previous_value=value, action=action)
            _withdraw_measurement(state, name, value)
        group = sorted({_lab_id(n) for n in names})
        if action != "withdraw" and group not in pending:
            pending = [*pending, group]

    resolved = {_lab_id(lab.name) for lab in (confirmed or {}).get("labs", ())}
    if target and action == "withdraw":
        resolved.update(group)
    # 不匹配的撤回、同块中已被覆盖的行或只有单位的记录都不能解除核验。
    if updates:
        active = {_values(row) for row in effective_report_rows(profile)}
        for row in updates:
            if (_values(row) in active and row["unit"] and _READING.fullmatch(row["value"])
                    and any(lab.name == row["name"] and lab.value == float(row["value"])
                            and lab.unit == row["unit"] for lab in profile.labs)):
                resolved.add(_lab_id(row["original_name"] or row["name"]))
    waiting = [group for group in pending if not resolved.intersection(group)]
    # pending_fields 是与计划发布、跨轮复核共用的门禁。单纯道谢仍可直答。
    fields = set(entry.get("pending_fields", ()))
    if waiting:
        entry["pending_labs"] = waiting
        fields.add("labs")
        entry["requires_safety_review"] = True
    else:
        fields.discard("labs")
    if fields:
        entry["pending_fields"] = sorted(fields)
    else:
        entry.pop("pending_fields", None)
