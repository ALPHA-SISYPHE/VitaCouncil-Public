"""Opt-in, two-request gateway check. No changes to the default expert transport."""
import argparse
import json
import secrets

from core.model_client import ChatCompletion, ModelCallManager, ModelCallError, ModelConfig, ModelResponseError

TOOL = {"type": "function", "function": {
    "name": "get_probe_code", "description": "Return the current one-time test code.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}}


class ProbeTransport:
    """Single-use transport bound to one synthetic conversation."""
    def __init__(self, sdk, model):
        self.sdk = sdk
        self.model = model
        self.exchange = []

    def complete(self, messages, *, timeout):
        from openai import APIError
        try:
            reply = self.sdk.chat.completions.create(
                model=self.model, messages=[*messages, *self.exchange],
                tools=[TOOL], tool_choice="none" if self.exchange else "auto", timeout=timeout,
            )
        except APIError:
            raise ModelResponseError("原生工具请求未成功") from None
        message = reply.choices[0].message.model_dump(mode="json", exclude_none=True)
        return ChatCompletion(json.dumps(message), getattr(reply.usage, "prompt_tokens", None),
                              getattr(reply.usage, "completion_tokens", None))


def probe(config, *, transport=None):
    import httpx
    from openai import OpenAI

    if transport is None and not config.base_url.startswith("https://"):
        raise ValueError("真实探测仅接受 HTTPS")
    with OpenAI(api_key=config.api_key, base_url=config.base_url, max_retries=0,
                http_client=httpx.Client(transport=transport, follow_redirects=False)) as sdk:
        client = ProbeTransport(sdk, config.model)
        manager = ModelCallManager(client, max_retries=0, timeout=120)
        messages = [{"role": "user", "content": "请调用一次 get_probe_code，收到结果后仅回复返回的代码。"}]
        passed = False
        with manager.activate("native-probe"):
            try:
                first = json.loads(manager.call(messages))
                call, = first["tool_calls"]
                if (call["type"] != "function" or not call["id"]
                        or call["function"]["name"] != TOOL["function"]["name"]
                        or json.loads(call["function"]["arguments"]) != {}):
                    raise ValueError("工具或参数不符")
                code = secrets.token_hex(8)
                client.exchange = [
                    {"role": "assistant", "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": call["id"], "content": code},
                ]
                last = json.loads(manager.call(messages))
                passed = not last.get("tool_calls") and last.get("content", "").strip() == code
            except (KeyError, ValueError, TypeError, ModelCallError):
                pass
        return {"passed": passed, "usage": manager.summarize("native-probe").model_dump(mode="json")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅探测原生工具往返，最多两次真实模型请求")
    parser.add_argument("--live", required=True, action="store_true", help="允许真实请求")
    parser.parse_args()
    report = probe(ModelConfig.from_env())
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report["passed"] else 1)
