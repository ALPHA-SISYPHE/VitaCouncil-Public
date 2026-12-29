"""LangGraph routes decisions. SessionStore remains the only persistent ledger."""
from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from langgraph.graph import END, START, StateGraph

from core.scheduler import Decision
from core.schemas import DispatchAction, ExpertId
from core.session import SessionState

if TYPE_CHECKING:
    from core.engine import Engine


class GraphState(TypedDict, total=False):
    session: SessionState
    decision: Decision | None
    outcome: object


def build_workflow(engine: Engine):
    def entry(value):
        engine._extract_entry_profile(value["session"])
        return {}

    def plan(value):
        return {"decision": engine._plan_step(value["session"])}

    def route(value):
        decision = value["decision"]
        if decision is None:
            return END
        if decision.action == DispatchAction.QUARANTINE_AND_REFOCUS:
            return "isolate"
        if decision.action == DispatchAction.SYNTHESIZE_AND_STOP:
            return "finish"
        return "execute"

    def execute(value):
        # Recheck queued changes before recording or charging the selected turn.
        if not engine._begin_step(value["session"], value["decision"]):
            return {"decision": None}
        return {}

    def expert(role):
        def invoke(value):
            return {"outcome": engine._invoke(value["session"], role, value["decision"])}
        return invoke

    def verify(value):
        engine._review_step(value["session"], value["decision"], value["outcome"])
        return {"outcome": None}

    def isolate(value):
        state, choice = value["session"], value["decision"]
        with engine.store.lock(state.session_id):
            if not state.terminal and not state.pending_conditions:
                engine._record_dispatch(state, choice.action, choice.reason, target=None,
                                        triggered=choice.conflicts)
                engine._quarantine_conflict(state, choice.quarantine)
        return {}

    def finish(value):
        state, choice = value["session"], value["decision"]
        engine.finish_turn(state, choice)
        return {}

    graph = StateGraph(GraphState)
    for node in (entry, plan, execute, verify, isolate, finish):
        graph.add_node(node.__name__, node)
    graph.add_edge(START, "entry")
    graph.add_edge("entry", "plan")
    graph.add_conditional_edges("plan", route, ["execute", "isolate", "finish", END])
    graph.add_conditional_edges("execute", lambda s: s["decision"].target.value if s["decision"] else "plan",
                                ["plan", *(r.value for r in ExpertId)])
    for role in ExpertId:
        graph.add_node(role.value, expert(role))
        graph.add_edge(role.value, "verify")
    graph.add_edge("verify", "plan")
    graph.add_edge("isolate", "plan")
    graph.add_conditional_edges("finish", lambda s: END if s["session"].terminal else "plan", [END, "plan"])
    return graph.compile()
