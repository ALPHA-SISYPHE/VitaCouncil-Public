"""成员 B 内部传输适配与提示投影。业务权限仍由领域工具验证。"""

from __future__ import annotations

import json
import re


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON字段重复")
        result[key] = value
    return result


def _load_object(value):
    return json.loads(value, object_pairs_hook=_unique_object)


def _repair_answer_quotes(value: str) -> str:
    """仅修复完整对象中 answer 字符串里的裸引号，歧义候选一律拒绝。"""
    if not (value.startswith("{") and value.endswith("}")):
        raise ValueError("不是完整对象")
    start = re.search(r'"answer"\s*:\s*"', value)
    if not start:
        raise ValueError("没有可修复的答复字段")
    candidates = []
    for match in re.finditer(r'(?<!\\)"(?=\s*(?:,\s*"(?:tool_calls|profile_changes|food_facts)"\s*:|}))', value[start.end():]):
        end = start.end() + match.start()
        content = value[start.end():end]
        escaped, backslashes = [], 0
        for char in content:
            if char == '"' and backslashes % 2 == 0:
                escaped.append('\\')
            escaped.append(char)
            backslashes = backslashes + 1 if char == '\\' else 0
        candidate = value[:start.end()] + "".join(escaped) + value[end:]
        try:
            parsed = _load_object(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
            candidates.append(candidate)
    if len(candidates) != 1:
        raise ValueError("字符串修复不唯一或对象不完整")
    return candidates[0]


def json_object_text(text: str) -> str:
    """只接受唯一完整对象，允许围栏和说明，不猜截断对象或多个候选。"""
    value = text.strip()
    try:
        obj = _load_object(value)
        if isinstance(obj, dict):
            return value
        raise ValueError("响应须为对象")
    except json.JSONDecodeError:
        pass
    if value.startswith("{") and value.endswith("}"):
        return _repair_answer_quotes(value)
    fences = list(re.finditer(r"```(?:json)?\s*\n?([\s\S]*?)```", value, re.I))
    if fences:
        if len(fences) != 1 or re.search(r"[{}\[\]]", value[:fences[0].start()] + value[fences[0].end():]):
            raise ValueError("多个结构候选")
        candidate = fences[0][1].strip()
        try:
            parsed = _load_object(candidate)
        except json.JSONDecodeError:
            candidate = _repair_answer_quotes(candidate)
            parsed = _load_object(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("响应须为对象")
        return candidate
    decoder = json.JSONDecoder()
    candidates = []
    pos = 0
    while pos < len(value):
        if value[pos] != "{":
            pos += 1
            continue
        obj, size = decoder.raw_decode(value[pos:])
        if not isinstance(obj, dict):
            raise ValueError("响应须为对象")
        candidates.append(value[pos:pos + size])
        pos += size
    if len(candidates) != 1 or "```" in value:
        raise ValueError("没有唯一完整对象")
    return candidates[0]


def decision_fields(text, change_type, food_type):
    """附带事实逐项隔离，合法工具与答复保持原样，警告只供审计。"""
    fields = _load_object(json_object_text(text))
    warnings = []
    for key, schema in (("profile_changes", change_type), ("food_facts", food_type)):
        items = fields.get(key, [])
        if not isinstance(items, list):
            fields[key] = []
            warnings.append(f"{key}不是列表，已隔离该附带字段")
            continue
        accepted = []
        if len(items) > 20:
            warnings.append(f"{key}超出附带事实数量上限，超出部分已隔离")
        for index, item in enumerate(items[:20]):
            try:
                accepted.append(schema.model_validate(item))
            except ValueError:
                warnings.append(f"{key}[{index}]结构无效，已单项隔离")
        fields[key] = accepted
    return fields, warnings


def tagged_tools(text: str) -> list[dict]:
    """兼容后端 function 标签，保留所有参数，未知结构一律拒绝。"""
    value = text.strip()
    blocks = list(re.finditer(r"<tool_call>\s*<function=([A-Za-z_][\w]*)>(.*?)</function>\s*</tool_call>", value, re.S))
    if not blocks or re.sub(r"<tool_call>\s*<function=[A-Za-z_][\w]*>.*?</function>\s*</tool_call>", "", value, flags=re.S).strip():
        raise ValueError("工具标签不完整或混有其他内容")
    calls = []
    for block in blocks:
        args = {}
        body = block[2]
        params = list(re.finditer(r"<parameter=([A-Za-z_][\w]*)>(.*?)</parameter>", body, re.S))
        if re.sub(r"<parameter=[A-Za-z_][\w]*>.*?</parameter>", "", body, flags=re.S).strip():
            raise ValueError("工具参数标签无效")
        for param in params:
            if param[1] in args:
                raise ValueError("工具参数重复")
            raw = param[2].strip()
            try:
                args[param[1]] = json.loads(raw)
            except json.JSONDecodeError:
                if not raw or raw[0] in '{["' or re.search(r"[<>]", raw):
                    raise ValueError("工具参数不完整") from None
                args[param[1]] = raw
        calls.append({"name": block[1], "arguments": args})
    return calls


def internal_answer(text: str, tool_names=()) -> bool:
    names = set(tool_names) | {"check_indicator", "generate_week", "lookup_risk_rules", "recalculate",
                               "check_joint", "check_health_claim", "audit_risk", "estimate_energy",
                               "food_lookup", "search_meals", "get_profile", "get_history", "query_health_records"}
    return bool(any(re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])", text, re.I) for name in names)
                or re.search(r"tool_calls|<\s*/?\s*(?:tool_call|function|parameter|think)\b|"
                             r"工具调用决策|建议调用的工具|工具决策参考|基于当前画像的回复参考|"
                             r"模型总结不一致|拒绝\d+项|hidden", text, re.I))


def compact_schema(schema: dict) -> dict:
    """保留字段、枚举及必要结构，去掉 Pydantic 注解和重复定义。"""
    defs = schema.get("$defs", {})
    def walk(node):
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return walk(defs[node["$ref"].split("/")[-1]])
        return {key: walk(value) for key, value in node.items()
                if key not in {"$defs", "title", "description", "default", "examples", "additionalProperties"}}
    return walk(schema)


def compact_records(records: list[dict], limit=8) -> list[dict]:
    keys = {"field", "target", "value", "quote", "subject", "timing", "status", "reason", "safety", "food_ids"}
    return [{k: v for k, v in item.items() if k in keys} for item in records[-limit:]]


def compact_history(history: list[dict]) -> list[dict]:
    return [{"role": item["role"], "content": item["content"] if item["role"] == "user"
             else item["content"][:450]} for item in history[-4:]]


def compact_profile(profile) -> dict:
    return {k: v for k, v in profile.model_dump(mode="json").items()
            if k not in {"raw_text", "user_id"} and v is not None and v != []}
