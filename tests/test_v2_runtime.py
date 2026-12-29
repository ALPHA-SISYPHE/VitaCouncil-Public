"""Gateway markup, budget and long-history projections, using a recording transport only."""
import json

import pytest

from agents.live_runtime import run_model_tool_loop
from core.model_client import ChatCompletion, ModelCallManager, install_manager
from core.schemas import BlackboardContext, UserHealthProfile


TOOLS = [{"name": "lookup", "parameters": {"type": "object", "properties": {
    "scope": {"enum": ["period", "meal"]},
    "days": {"type": "integer", "minimum": 1, "maximum": 366},
    "items": {"type": "array", "items": {"type": "number"}}},
    "required": ["scope", "days"], "additionalProperties": False}}]


def field(name, payload, string="false"):
    return f'<｜DSML｜ parameter name="{name}" string="{string}">{payload}</｜DSML｜ parameter>'


def call(raw):
    return f'<｜DSML｜ invoke name="lookup">{raw}</｜DSML｜ invoke>'


def wrap(calls):
    return f'<｜DSML｜ calls>\n{calls}\n</｜DSML｜ calls>'


def run(monkeypatch, payload, history=None):
    monkeypatch.delenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", raising=False)
    messages, executed = [], []
    replies = iter([payload, "已经核对。"])

    class Client:
        model = "offline"
        def complete(self, data, *, timeout):
            messages.append(list(data))
            return ChatCompletion(next(replies), 1, 1)

    def execute(name, args):
        executed.append((name, args))
        return {"status": "ok"}

    manager = ModelCallManager(Client(), max_retries=0)
    profile = UserHealthProfile(raw_text="最近的一次修改", constraints=["长期条件"])
    with install_manager(manager), manager.activate("offline"):
        answer, trace, _ = run_model_tool_loop(
            profile, BlackboardContext(), skill="offline", tools=TOOLS, execute=execute,
            fallback="需要确认。", history=history or [])
    return executed, messages, answer, trace


SCOPE = field("scope", "period", "true")
DAYS = field("days", "90")
ARGS = SCOPE + DAYS + field("items", "[3, 1.1]")


@pytest.mark.parametrize("markup", [call(ARGS), call(ARGS).replace("｜", "｜｜"),
                                   call(field("arguments", '{"scope":"period","days":90,"items":[3,1.1]}'))])
def test_native_gateway_named_fields_and_object_wrapper_share_one_schema(monkeypatch, markup):
    executed, messages, answer, trace = run(monkeypatch, wrap(markup))
    assert executed == [("lookup", {"scope": "period", "days": 90, "items": [3, 1.1]})]
    assert len(messages) == 2 and answer == "已经核对。"
    assert trace[0]["tool"] == "lookup"


@pytest.mark.parametrize("invalid", [
    SCOPE + SCOPE + DAYS, SCOPE + DAYS + "extra", SCOPE + field("days", "true"),
    SCOPE + field("days", "0"), SCOPE + field("days", "NaN"),
    SCOPE + field("days", "5", "true"), SCOPE + field("days", "4.2"),
    SCOPE + DAYS + field("unregistered", "1"), SCOPE + field("days", "{}"),
    SCOPE + DAYS + field("arguments", "{}"), SCOPE + DAYS + field("items", "[Infinity]"),
    SCOPE + field("days", "9e"), field("scope", DAYS, "true") + DAYS,
    field("arguments", '{"scope":"period","days":5,"days":90}'),
])
def test_markup_invalid_requests_never_execute_or_surface(monkeypatch, invalid):
    executed, messages, answer, trace = run(monkeypatch, wrap(call(invalid)))
    assert not executed and len(messages) == 2
    assert trace[0]["kind"] == "invalid_tool_request"
    assert "DSML" not in answer


def test_malformed_tail_cannot_partially_execute_first_call(monkeypatch):
    executed, _, _, trace = run(monkeypatch, wrap(call(ARGS) + call(DAYS + DAYS)))
    assert not executed and trace[0]["kind"] == "invalid_tool_request"


def test_long_history_keeps_stable_source_indices_and_recent_user_constraints(monkeypatch):
    history = [{"role": "user", "content": f"已发送资料 {n} " + "a"*440} for n in range(76)]
    _, messages, _, _ = run(monkeypatch, "消息已收到。", history)
    sources = json.loads(next(row["content"].split("\n", 1)[1] for row in messages[0]
                              if "source_index 从 0" in row["content"]))
    assert len(sources) <= 38
    assert sources[-2:] == [{"source_index": 76, "text": "最近的一次修改"},
                            {"source_index": 77, "text": "长期条件"}]
    assert sources[-3] == {"source_index": 75, "text": history[-1]["content"]}
    assert all(row["source_index"] != 0 for row in sources)
