"""统一的模型调用入口 call_model(messages) -> str。

协议第 2 节要求三位专家共用 A 的模型调用入口和用量记录：B、C 不自行创建客户端，
也不自行累计 Token。官方 SDK 按需加载，导入时不会读取密钥或发起请求。

- 客户端通过构造参数注入，便于 Mock 测试；支持 OpenAI Responses 与 Chat Completions。
- 每次实际请求尝试都记一条调用记录，重试不会被漏记；失败时用量按未知处理，不伪造数字。
- 同一会话内可汇总，不同会话互不串账；未绑定会话的调用归入独立账本。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from core.schemas import TokenUsage

logger = logging.getLogger(__name__)

MODEL_ENV = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
TIMEOUT_ENV = "VITACOUNCIL_MODEL_TIMEOUT_SECONDS"
_REDACTED = "***"
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),                     # 常见密钥形态
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{8,}"),      # Authorization 头
    re.compile(r"(?i)\b(api[_-]?key|authorization|token|password)(\s*[:=]\s*)(\S+)"),
)
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731 - 允许测试替换时钟


class ModelCallError(RuntimeError):
    """模型调用失败的统一异常，消息可直接展示给页面。"""


class ModelConfigError(ModelCallError):
    """缺少必要配置，属于部署错误，不重试。"""


class ModelCallTimeout(ModelCallError):
    """单次请求超时，属于可重试错误。"""


class ModelResponseError(ModelCallError):
    """服务商返回了无法使用的内容，属于可重试错误。"""


class ModelNetworkError(ModelCallError):
    """连接失败，可以在预算内重试。"""


class ModelHTTPError(ModelCallError):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"模型服务 HTTP {status}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 保证一次计量对应一次请求，且不把 Authorization 交给重定向目标。
        return None


def redact(text: str) -> str:
    """去掉可能出现在异常信息里的密钥，保留字段名便于排查。"""
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 3:
            cleaned = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", cleaned)
        elif pattern.groups == 2:
            cleaned = pattern.sub(lambda m: f"{m.group(1)} {_REDACTED}", cleaned)
        else:
            cleaned = pattern.sub(_REDACTED, cleaned)
    return cleaned


def _as_mapping(message: Any) -> Mapping[str, Any]:
    """接受 dict 或带 role/content 属性的对象，例如各家的 LiteLLM 风格消息。"""
    if isinstance(message, Mapping):
        return message
    role = getattr(message, "role", None)
    content = getattr(message, "content", None)
    if role is None or content is None:
        raise TypeError("messages 每项须含字符串 role 和 content")
    return {"role": role, "content": content}


def normalize_messages(messages: Sequence[Any]) -> list[dict[str, str]]:
    """只保留 role 与 content，其他字段不下发，也不写入日志。"""
    normalized = []
    for item in messages:
        entry = _as_mapping(item)
        role, content = entry.get("role"), entry.get("content")
        if not isinstance(role, str) or not isinstance(content, str):
            raise TypeError("messages 每项的 role 和 content 须为字符串")
        normalized.append({"role": role, "content": content})
    if not normalized:
        raise ValueError("messages 不能为空")
    return normalized


@dataclass(frozen=True)
class ModelConfig:
    """Immutable per-client settings. Legacy CLI and test clients default to Chat Completions."""

    api_key: str
    base_url: str
    model: str
    protocol: str = "chat"
    reasoning_effort: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ModelConfig:
        source = os.environ if env is None else env
        missing = [name for name in MODEL_ENV if not str(source.get(name, "")).strip()]
        if missing:
            raise ModelConfigError(f"缺少模型配置：{', '.join(missing)}")
        base_url = str(source["OPENAI_BASE_URL"]).strip()
        try:
            url = urlsplit(base_url)
            valid = (url.scheme in ("https", "http") and bool(url.hostname)
                     and not (url.username or url.password or url.query or url.fragment))
        except ValueError:
            valid = False
        if not valid:
            raise ModelConfigError("OPENAI_BASE_URL 须为合法的 HTTP(S) 服务基址")
        return cls(
            api_key=str(source["OPENAI_API_KEY"]).strip(), base_url=base_url,
            model=str(source["OPENAI_MODEL"]).strip(),
        )


    def __repr__(self) -> str:  # 避免 repr 或日志带出密钥
        return "ModelConfig(configured=True)"

    __str__ = __repr__


@dataclass(frozen=True)
class ChatCompletion:
    """原生工具调用可以仅含 tool_calls，缺失的文本统一为 ""，用量未知时保留 None。"""

    content: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    tool_calls: list[dict[str, Any]] | None = None
    encrypted_reasoning: tuple[dict[str, Any], ...] = field(default=(), repr=False)


@runtime_checkable
class ModelClient(Protocol):
    """可注入的底层客户端。测试替身只需实现这两项。"""

    model: str

    def complete(self, messages: list[dict[str, str]], *, timeout: float) -> ChatCompletion: ...


def _tool_calls(calls: Any) -> list[dict[str, Any]]:
    """Only replay standard function calls. Arguments remain JSON strings for B."""
    if not isinstance(calls, list) or not calls:
        raise ValueError("tool_calls 须为非空列表")
    result = []
    seen = set()
    for call in calls:
        if hasattr(call, "model_dump"):
            call = call.model_dump()
        if not isinstance(call, Mapping) or call.get("type") != "function":
            raise ValueError("不支持的工具调用类型")
        cid, fn = call.get("id"), call.get("function")
        if (not isinstance(cid, str) or not cid.strip() or cid in seen
                or not isinstance(fn, Mapping) or not isinstance(fn.get("name"), str)
                or not fn["name"].strip() or not isinstance(fn.get("arguments"), str)):
            raise ValueError("工具调用缺少有效标识、函数名或参数")
        seen.add(cid)
        result.append({"id": cid, "type": "function",
                       "function": {"name": fn["name"], "arguments": fn["arguments"]}})
    return result


def normalize_native_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    result = []
    for message in messages:
        if isinstance(message, Mapping):
            data = message
        else:
            data = {k: getattr(message, k, None) for k in ("role", "content", "tool_calls", "tool_call_id")}
        role, content = data.get("role"), data.get("content")
        if not isinstance(role, str):
            raise TypeError("消息 role 须为字符串")
        item = {"role": role, "content": content}
        if role == "assistant" and data.get("tool_calls"):
            item["tool_calls"] = _tool_calls(data["tool_calls"])
            if opaque := data.get("_encrypted_reasoning"):
                item["_encrypted_reasoning"] = [
                    {"type": "reasoning", "id": part["id"], "summary": [],
                     "encrypted_content": part["encrypted_content"]}
                    for part in opaque if isinstance(part, dict) and isinstance(part.get("id"), str)
                    and isinstance(part.get("encrypted_content"), str)
                ]
        elif role == "tool":
            cid = data.get("tool_call_id")
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError("工具结果缺少 tool_call_id")
            item["tool_call_id"] = cid
        if not isinstance(content, str) and not (content is None and "tool_calls" in item):
            raise TypeError("消息缺少有效 content")
        result.append(item)
    if not result:
        raise ValueError("messages 不能为空")
    return result


class OpenAISDKClient:
    """The manager owns retries, deadlines and accounting for both channels."""

    def __init__(self, config: ModelConfig, *, transport=None):
        self.model = config.model
        self._config = config
        self._transport = transport
        if (config.protocol not in {"chat", "responses"} or
                config.protocol == "responses" and config.reasoning_effort not in {"low", "medium", "high"}):
            raise ModelConfigError("模型协议或推理档配置无效")
        self.uses_responses = config.protocol == "responses"
        self.reasoning_effort = config.reasoning_effort
        self._sdk = None
        self._init_lock = threading.Lock()

    def _check_wire(self, response) -> None:
        """Opt-in launch check. Log only fixed labels, counts and comparisons, never messages."""
        request = response.request
        body = json.loads(request.content)
        path = "/responses" if self.uses_responses else "/chat/completions"
        logger.warning(
            "VitaCouncil model check: endpoint_match=%s model_match=%s effort_match=%s "
            "tools=%d outputs=%d json=%s status=%d",
            str(request.url) == self._config.base_url.rstrip("/") + path,
            body.get("model") == self.model,
            (body.get("reasoning") or {}).get("effort") == self.reasoning_effort,
            len(body.get("tools", [])),
            sum(item.get("type") == "function_call_output" for item in body.get("input", [])),
            "format" in body.get("text", {}) or "response_format" in body, response.status_code,
        )

    def warm_local(self) -> None:
        """Initialize the local SDK resources only. No probe, socket or model request."""
        sdk = self._client()
        if self.uses_responses:
            _ = sdk.responses
        else:
            _ = sdk.chat.completions

    def _client(self):
        with self._init_lock:
            if self._sdk is None:
                import httpx
                from openai import OpenAI

                self._sdk = OpenAI(
                    api_key=self._config.api_key, base_url=self._config.base_url, max_retries=0,
                    http_client=httpx.Client(
                        # httpx builds a transport per environment proxy. Load the same verified
                        # trust roots once, keeping proxy and system CA overrides enabled.
                        verify=httpx.create_ssl_context() if self._transport is None else True,
                        follow_redirects=False, transport=self._transport,
                        event_hooks={"response": [self._check_wire]}
                        if os.getenv("VITACOUNCIL_VERIFY_WIRE") == "1" else None,
                    ),
                )
            return self._sdk

    def complete(self, messages, *, timeout: float) -> ChatCompletion:
        response = self.complete_native(messages, timeout=timeout)
        if response.tool_calls and not response.content:
            raise ModelResponseError("文本调用未返回文本")
        return response

    def complete_native(self, messages, *, timeout: float, tools=None, tool_choice=None,
                        response_format=None) -> ChatCompletion:
        import openai

        options = dict(tools=tools, tool_choice=tool_choice, response_format=response_format)
        try:
            if self.uses_responses:
                from core.responses_api import parse_response, request_options
                request = request_options(messages, effort=self.reasoning_effort, **options)
                reply = self._client().responses.create(model=self.model, timeout=timeout, **request)
                return parse_response(reply)
            reply = self._client().chat.completions.create(
                model=self.model, messages=messages, temperature=0, timeout=timeout,
                **{key: value for key, value in options.items() if value is not None},
            )
        except openai.APITimeoutError:
            raise ModelCallTimeout("模型请求超时") from None
        except openai.APIStatusError as exc:
            raise ModelHTTPError(exc.status_code) from None
        except openai.APIConnectionError:
            raise ModelNetworkError("模型服务连接失败") from None
        except openai.APIError:
            raise ModelResponseError("模型服务响应异常") from None

        try:
            message = reply.choices[0].message
            calls = _tool_calls(message.tool_calls) if message.tool_calls else None
            content = "" if calls and message.content is None else message.content
            if not isinstance(content, str):
                raise ValueError
        except (AttributeError, IndexError, TypeError, ValueError, KeyError):
            raise ModelResponseError("无效的模型响应") from None
        return ChatCompletion(content, _optional_count(getattr(reply.usage, "prompt_tokens", None)),
                              _optional_count(getattr(reply.usage, "completion_tokens", None)), calls)


class OpenAICompatibleClient:
    """OpenAI 兼容的 /chat/completions 实现，仅用标准库。"""

    def __init__(self, config: ModelConfig, *, transport: Callable[..., Any] | None = None) -> None:
        self._config = config
        self._transport = transport or _post_json
        self.model = config.model

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> OpenAICompatibleClient:
        return cls(ModelConfig.from_env(env))

    def complete(self, messages: list[dict[str, str]], *, timeout: float) -> ChatCompletion:
        url = f"{self._config.base_url.rstrip('/')}/chat/completions"
        payload = {"model": self._config.model, "messages": messages, "temperature": 0}
        headers = {"Authorization": f"Bearer {self._config.api_key}",
                   "Content-Type": "application/json"}
        body = self._transport(url, payload, headers, timeout)
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ModelResponseError("响应缺少 choices[0].message.content") from None
        if not isinstance(content, str):
            raise ModelResponseError("响应 content 不是字符串")
        usage = body.get("usage")
        if not isinstance(usage, Mapping):
            usage = {}
        return ChatCompletion(
            content=content,
            prompt_tokens=_optional_count(usage.get("prompt_tokens")),
            completion_tokens=_optional_count(usage.get("completion_tokens")),
        )


def _optional_count(value: Any) -> int | None:
    """服务商未返回或返回异常时记 None，表示未知，不冒充 0。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str],
               timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        raise ModelHTTPError(status) from None
    except TimeoutError:
        raise ModelCallTimeout("模型请求超时") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise ModelCallTimeout("模型请求超时") from None
        raise ModelNetworkError("模型服务连接失败") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ModelResponseError("响应不是合法 JSON") from None


def _failure_kind(exc: Exception) -> tuple[str, bool]:
    if isinstance(exc, ModelHTTPError):
        return str(exc), exc.status in (408, 429) or 500 <= exc.status <= 599
    if isinstance(exc, (ModelCallTimeout, TimeoutError)):
        return "模型请求超时", True
    if isinstance(exc, (ModelNetworkError, ConnectionError)):
        return "模型服务连接失败", True
    if isinstance(exc, ModelResponseError):
        return "模型响应格式错误", True
    return "模型客户端执行失败", False


@dataclass(frozen=True)
class CallRecord:
    """单次模型请求尝试。失败一次也记一条，便于核对重试成本。"""

    attempt: int
    session_id: str | None
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    ok: bool
    error: str | None = None
    created_at: datetime = field(default_factory=lambda: NOW())

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.completion_tokens is None:
            return None
        return self.prompt_tokens + self.completion_tokens


@dataclass
class CallGroup:
    """单次调用的记录视图。会话总账仍只登记一次，独立请求可交错返回。"""

    session_id: str
    stopped: Callable[[], bool] | None = None
    records: list[CallRecord] = field(default_factory=list, init=False)
    in_flight: threading.Event = field(default_factory=threading.Event, init=False)


class UsageLedger:
    """按会话汇总用量。同一会话多次调用可以累加，不同会话各用各的台账。"""

    def __init__(self, manager: ModelCallManager, *, key: str | None = None) -> None:
        self._manager = manager
        self._key = key

    @property
    def key(self) -> str | None:
        return self._key

    @property
    def manager(self) -> ModelCallManager:
        """调用方需要把该台账的上下文交给 call_model 时使用。"""
        return self._manager

    @property
    def records(self) -> list[CallRecord]:
        return self._manager.records(self._key)

    def usage(self) -> TokenUsage:
        return self._manager.summarize(self._key)


class ModelCallManager:
    """统一模型入口。单次请求超时优先用显式参数，其次用环境配置，默认 120 秒。

    可在启动前设 VITACOUNCIL_MODEL_TIMEOUT_SECONDS 覆盖默认值。多次工具往返
    各自有独立超时，和会话等待、澄清倒计时无关。
    """

    def __init__(self, client: ModelClient | None = None, *, max_retries: int = 2,
                 extract_profile: bool | None = None,
                 config_loader: Callable[[], ModelConfig] | None = None,
                 retry_backoff: float = 0.2, timeout: float | None = None,
                 cost_per_million_rmb: tuple[float, float] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        # Injected transports may only implement expert turns. Opt in to the opening protocol.
        self.extract_profile = (client is None) if extract_profile is None else extract_profile
        self._explicit = client
        self._config_loader = config_loader
        self._cache: tuple[ModelConfig, ModelClient] | None = None
        self._lock = threading.RLock()
        self._records: dict[str | None, list[CallRecord]] = {}
        self._group: ContextVar[CallGroup | None] = ContextVar("vita_model_group", default=None)
        # 专家在自己的工具循环中可临时关闭网络重试，不能改写并发会话的策略。
        self._retries = ContextVar("vita_model_retries", default=self._retry_count(max_retries))
        if not math.isfinite(retry_backoff) or retry_backoff < 0:
            raise ModelConfigError("模型重试等待须为非负的有限秒数")
        self.retry_backoff = retry_backoff
        configured = os.environ.get(TIMEOUT_ENV, "120") if timeout is None else timeout
        try:
            self.timeout = float(configured) if not isinstance(configured, bool) else 0.0
        except (TypeError, ValueError, OverflowError):
            raise ModelConfigError("模型请求超时须为正的有限秒数") from None
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ModelConfigError("模型请求超时须为正的有限秒数")
        if cost_per_million_rmb is not None and (
            len(cost_per_million_rmb) != 2
            or any(not math.isfinite(price) or price < 0 for price in cost_per_million_rmb)
        ):
            raise ModelConfigError("模型价格须分别提供非负的每百万输入和输出 Token 价格")
        self.cost_per_million_rmb = cost_per_million_rmb
        self._sleep = sleep

    # ---- 客户端与配置 ----
    @staticmethod
    def _retry_count(value: int) -> int:
        if type(value) is not int or value < 0:
            raise ModelConfigError("模型重试次数须为非负整数")
        return value

    @property
    def max_retries(self) -> int:
        return self._retries.get()

    @max_retries.setter
    def max_retries(self, value: int) -> None:
        self._retries.set(self._retry_count(value))

    @property
    def client(self) -> ModelClient:
        if self._explicit is not None:
            return self._explicit
        with self._lock:
            if self._config_loader is not None and self._cache is not None:
                return self._cache[1]
            config = self._config_loader() if self._config_loader is not None else ModelConfig.from_env()
            if self._cache is None or self._cache[0] != config:
                self._cache = (config, OpenAISDKClient(config))
            return self._cache[1]

    @property
    def model(self) -> str:
        return self.client.model

    # ---- 调用 ----
    def failure_notice(self, key: str) -> str | None:
        """Only product sessions have a named provider. Never reflect a gateway response."""
        if self._config_loader is None:
            return None
        try:
            client = self.client
        except ModelConfigError:
            return "本机模型凭据未配置或格式无效，请检查所选服务的密钥。"
        errors = [record.error for record in self.records(key) if not record.ok]
        if errors and getattr(client, "uses_responses", False):
            return f"本轮有请求失败（{errors[-1]}），未切换到其他模型。请稍后重试。"
        return None

    def bind(self, session_id: str) -> UsageLedger:
        """把后续 call_model 计入该会话。会话之间互不可见。"""
        return UsageLedger(self, key=session_id)

    def detached_ledger(self) -> UsageLedger:
        """未绑定会话时的独立台账，不与任何会话混算。"""
        return UsageLedger(self, key=None)

    @property
    def uses_responses(self) -> bool:
        try:
            return getattr(self.client, "uses_responses", False) is True
        except ModelConfigError:
            return False

    @property
    def supports_native_tools(self) -> bool:
        try:
            return callable(getattr(self.client, "complete_native", None))
        except ModelConfigError:
            return False

    @contextmanager
    def capture(self, group: CallGroup):
        token = self._group.set(group)
        try:
            yield
        finally:
            self._group.reset(token)

    def _active_group(self) -> CallGroup | None:
        group = self._group.get()
        return group if group and group.session_id == current_session_id.get() else None

    def progress_records(self, key: str) -> list[CallRecord]:
        group = self._active_group()
        if group and group.session_id == key:
            return group.records.copy()
        return self.records(key)

    def _check_active(self) -> None:
        # 在请求计量边界之前阻止取消或紧急插话后的二次纠偏，不产生虚假失败记录。
        group = self._active_group()
        if group and group.stopped and group.stopped():
            raise ModelCallError("本次请求已停止")

    def call(self, messages: Sequence[Any], *, max_retries: int | None = None) -> str:
        self._check_active()
        return self._request(normalize_messages(messages), max_retries).content

    def call_native(self, messages: Sequence[Any], *, tools=None, tool_choice=None,
                    response_format=None, max_retries: int | None = None) -> ChatCompletion:
        self._check_active()
        options = dict(tools=tools, tool_choice=tool_choice, response_format=response_format)
        return self._request(normalize_native_messages(messages), max_retries, options)

    def _request(self, messages, max_retries, native_options=None) -> ChatCompletion:
        retries = self.max_retries if max_retries is None else self._retry_count(max_retries)
        client = self.client
        send = client.complete if native_options is None else getattr(client, "complete_native", None)
        if not callable(send):
            raise ModelConfigError("当前客户端不支持原生调用")
        group = self._active_group()
        for attempt in range(1, retries + 2):
            started = time.perf_counter()
            try:
                if group:
                    group.in_flight.set()
                try:
                    completion = send(messages, timeout=self.timeout, **(native_options or {}))
                finally:
                    if group:
                        group.in_flight.clear()
                if not isinstance(completion, ChatCompletion) or not isinstance(completion.content, str):
                    raise ModelResponseError("客户端未返回文本")
            except Exception as exc:
                error, retryable = _failure_kind(exc)
                error = redact(error)
                if self.uses_responses:
                    error = f"NC {error}"
                self._record(attempt, client.model, None, None, started, error=error)
                logger.warning("模型调用第 %d 次失败：%s", attempt, error)
                if not retryable or attempt > retries:
                    kind = ModelCallTimeout if isinstance(exc, (ModelCallTimeout, TimeoutError)) else ModelCallError
                    raise kind(f"模型调用失败（已尝试 {attempt} 次）：{error}") from None
                self._sleep(self.retry_backoff * attempt)
            else:
                self._record(
                    attempt, client.model, _optional_count(completion.prompt_tokens),
                    _optional_count(completion.completion_tokens), started,
                )
                return completion
        raise AssertionError("模型重试循环应返回或抛出明确错误")

    def _record(self, attempt: int, model: str, prompt: int | None, completion: int | None,
                started: float, *, error: str | None = None) -> None:
        session = current_session_id.get()
        record = CallRecord(
            attempt=attempt, session_id=session, model=redact(model),
            prompt_tokens=prompt, completion_tokens=completion,
            latency_ms=int((time.perf_counter() - started) * 1000),
            ok=error is None, error=error,
        )
        with self._lock:
            self._records.setdefault(session, []).append(record)
            if group := self._active_group():
                group.records.append(record)

    def records(self, key: str | None, *, since: int = 0) -> list[CallRecord]:
        with self._lock:
            return self._records.get(key, [])[since:]

    def summarize(self, key: str | None, *, since: int = 0) -> TokenUsage:
        """历史接口仍可按会话账本切片汇总。"""
        return self.summarize_records(self.records(key, since=since))

    def summarize_records(self, records: Sequence[CallRecord]) -> TokenUsage:
        """同一计费逻辑用于会话总账和专家本次实际发出的请求。"""
        if not records:
            return TokenUsage()
        prompt_total = sum(r.prompt_tokens for r in records if r.prompt_tokens is not None)
        completion_total = sum(r.completion_tokens for r in records if r.completion_tokens is not None)
        complete = all(r.total_tokens is not None for r in records)
        notes = [f"共 {len(records)} 次请求（含重试）"]
        failures = sum(not r.ok for r in records)
        if failures:
            notes.append(f"失败 {failures} 次")
        if not complete:
            notes.append("部分请求服务商未返回用量，合计为部分可知")
        return TokenUsage(
            prompt_tokens=prompt_total, completion_tokens=completion_total,
            total_tokens=prompt_total + completion_total, llm_calls=len(records),
            estimated_cost_rmb=self._cost(prompt_total, completion_total) if complete else None,
            usage_note="；".join(notes),
        )

    def _cost(self, prompt: int, completion: int) -> float | None:
        if self.cost_per_million_rmb is None:
            return None
        price_in, price_out = self.cost_per_million_rmb
        cost = (prompt * price_in + completion * price_out) / 1_000_000
        return round(cost, 6) if math.isfinite(cost) else None

    # ---- 会话绑定 ----
    def activate(self, session_id: str | None):
        """上下文管理器：在 with 块内，call_model 的用量记到该会话。"""
        return _SessionBinding(self, session_id)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


class _SessionBinding:
    def __init__(self, manager: ModelCallManager, session_id: str | None) -> None:
        self._manager = manager
        self._session_id = session_id
        self._token = None

    def __enter__(self) -> UsageLedger:
        self._token = current_session_id.set(self._session_id)
        return self._manager.bind(self._session_id)

    def __exit__(self, *exc_info) -> None:
        if self._token is not None:
            current_session_id.reset(self._token)
            self._token = None


# 当前会话由服务在后台线程内通过 activate() 绑定，专家无需知道自己是哪次会话。
current_session_id: ContextVar[str | None] = ContextVar("vita_session_id", default=None)
current_manager: ContextVar[ModelCallManager | None] = ContextVar("vita_manager", default=None)

_default: ModelCallManager | None = None
_default_lock = threading.Lock()


def default_manager() -> ModelCallManager:
    """进程级默认台账，第一次使用时才创建，导入模块不读取配置。"""
    global _default
    with _default_lock:
        if _default is None:
            _default = ModelCallManager()
        return _default


def get_manager() -> ModelCallManager:
    return current_manager.get() or default_manager()


def call_model(messages: Sequence[Any]) -> str:
    """统一模型调用入口：messages 为含字符串 role 和 content 的对象列表，返回文本。"""
    return get_manager().call(messages)


def call_model_native(messages: Sequence[Any], *, tools=None, tool_choice=None,
                      response_format=None) -> ChatCompletion:
    return get_manager().call_native(messages, tools=tools, tool_choice=tool_choice,
                                     response_format=response_format)


def current_usage() -> TokenUsage:
    """读取当前会话（未绑定时为独立台账）的累计用量。"""
    return get_manager().summarize(current_session_id.get())


def install_manager(manager: ModelCallManager):
    """服务的上下文管理器：在该作用域内 call_model 使用指定台账。"""
    return _ManagerBinding(manager)


class _ManagerBinding:
    def __init__(self, manager: ModelCallManager) -> None:
        self._manager = manager
        self._token = None

    def __enter__(self) -> ModelCallManager:
        self._token = current_manager.set(self._manager)
        return self._manager

    def __exit__(self, *exc_info) -> None:
        if self._token is not None:
            current_manager.reset(self._token)
            self._token = None
