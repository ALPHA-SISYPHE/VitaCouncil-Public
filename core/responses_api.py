"""Stateless Responses wire format for the shared expert loop.

The loop continues to own validation, dispatch and tool execution. Only the opaque,
encrypted reasoning envelope travels with a call, never to the trace or database.
"""
from __future__ import annotations

from typing import Any

from core.model_client import ChatCompletion, ModelResponseError, _optional_count, _tool_calls


def _inputs(messages):
    items = []
    pending: set[str] = set()
    for message in messages:
        role, text = message["role"], message["content"]
        if role == "tool":
            key = message["tool_call_id"]
            if key not in pending:
                raise ModelResponseError("工具回执与请求不匹配")
            pending.remove(key)
            items.append({"type": "function_call_output", "call_id": key, "output": text})
            continue
        if pending:
            raise ModelResponseError("工具调用缺少回执")
        if role not in {"user", "assistant", "system", "developer"}:
            raise ModelResponseError("无效的消息角色")
        calls = message.get("tool_calls")
        if not calls or text:
            items.append({"role": role, "content": text})
        if calls:
            items.extend(message.get("_encrypted_reasoning", ()))
            for call in calls:
                fn = call["function"]
                pending.add(call["id"])
                items.append({"type": "function_call", "name": fn["name"],
                              "arguments": fn["arguments"], "call_id": call["id"]})
    if pending:
        raise ModelResponseError("工具调用缺少回执")
    return items


def request_options(messages, *, effort, tools=None, tool_choice=None, response_format=None):
    # All system instructions at the start of a turn share the same priority.
    prefix = []
    for message in messages:
        if message["role"] != "system":
            break
        prefix.append(message["content"])
    inputs = _inputs(messages[len(prefix):] if len(prefix) < len(messages) else messages)
    options: dict[str, Any] = {
        "input": inputs, "store": False, "reasoning": {"effort": effort},
    }
    if prefix and len(prefix) < len(messages):
        options["instructions"] = "\n\n".join(prefix)
    if tools:
        functions = []
        for tool in tools:
            if tool.get("type") != "function":
                raise ModelResponseError("仅支持本地函数工具")
            fn = tool["function"]
            # Existing JSON schemas use optional fields. The local validator stays authoritative.
            functions.append({"type": "function", "name": fn["name"],
                              "description": fn.get("description", ""),
                              "parameters": fn.get("parameters", {"type": "object"}),
                              "strict": False})
        options.update(tools=functions, include=["reasoning.encrypted_content"])
        if tool_choice is not None:
            if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
                tool_choice = {"type": "function", "name": tool_choice["function"]["name"]}
            options["tool_choice"] = tool_choice
    if response_format is not None:
        kind = response_format.get("type")
        if kind == "json_schema":
            fmt = {"type": kind, **response_format["json_schema"]}
        elif kind in {"json_object", "text"}:
            fmt = {"type": kind}
        else:
            raise ModelResponseError("不支持的结构化输出格式")
        options["text"] = {"format": fmt}
    return options


def parse_response(reply) -> ChatCompletion:
    if getattr(reply, "error", None) or getattr(reply, "status", None) != "completed":
        raise ModelResponseError("Responses 请求未完整完成")
    calls, encrypted, parts = [], [], []
    try:
        for item in reply.output:
            if item.type == "function_call":
                if getattr(item, "status", None) not in (None, "completed"):
                    raise ValueError
                calls.append({"type": "function", "id": item.call_id,
                              "function": {"name": item.name, "arguments": item.arguments}})
            elif item.type == "reasoning":
                opaque = getattr(item, "encrypted_content", None)
                if isinstance(opaque, str) and opaque:
                    encrypted.append({"type": "reasoning", "id": item.id, "summary": [],
                                      "encrypted_content": opaque})
            elif item.type == "message":
                if item.role != "assistant" or getattr(item, "status", None) not in (None, "completed"):
                    raise ValueError
                for part in item.content:
                    if part.type != "output_text" or not isinstance(part.text, str):
                        raise ValueError
                    parts.append(part.text)
            else:
                raise ValueError
        text = "".join(parts)
        if not calls and not text.strip():
            raise ValueError
        checked = _tool_calls(calls) if calls else None
    except (AttributeError, ValueError, TypeError, KeyError):
        raise ModelResponseError("无效的 Responses 响应") from None
    usage = getattr(reply, "usage", None)
    return ChatCompletion(text, _optional_count(getattr(usage, "input_tokens", None)),
                          _optional_count(getattr(usage, "output_tokens", None)), checked,
                          tuple(encrypted) if checked else ())
