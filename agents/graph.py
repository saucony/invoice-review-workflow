"""One graph per invoice. The invoking Go or Python host owns tools and commits."""
import json
import os
from contextvars import ContextVar
from typing import Literal, TypedDict

# Keep all workflow state local even on a machine configured for tracing.
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

from langgraph.graph import START, END, StateGraph


class Extraction(TypedDict):
    status: Literal["verified", "repair", "corrected", "hold"]
    reason: str
    invoice: dict
    version: str


class Validation(TypedDict):
    status: Literal["clear", "hold", "reject", "recheck"]
    findings: list[dict]
    reason: str
    version: str


class Decision(TypedDict):
    recommendation: Literal["approve", "hold", "recheck"]
    reason: str


class State(TypedDict, total=False):
    extraction: Extraction
    validation: Validation
    decision: Decision


handler = ContextVar("handler", default=None)


def run_native(callback):
    """Bind a Python capability provider for this one invocation only."""
    token = handler.set(callback)
    try:
        return dispatch()["decision"]
    finally:
        handler.reset(token)


def invoke(operation: str, data: dict) -> dict:
    if (callback := handler.get()) is not None:
        return callback(operation, data)
    print(json.dumps({"op": operation, "input": data}, separators=(",", ":")), flush=True)
    return json.loads(input())


def extract(_: State) -> State:
    return {"extraction": invoke("extract", {})}


def repair(state: State) -> State:
    # The extractor sees a specific failed field and a new tool readback once.
    return {"extraction": invoke("repair", state["extraction"])}


def validate(state: State) -> State:
    return {"validation": invoke("validate", state["extraction"])}


def recheck(state: State) -> State:
    return {"validation": invoke("recheck", state["validation"])}


def refresh(state: State) -> State:
    return {"validation": invoke("refresh", state["decision"])}


def approve(state: State) -> State:
    return {"decision": invoke("approve", state["validation"])}


def critique(state: State) -> State:
    return {"decision": invoke("critique", state["decision"])}


def workflow():
    graph = StateGraph(State)
    for node in (extract, repair, validate, recheck, approve, critique, refresh):
        graph.add_node(node)
    graph.add_edge(START, "extract")
    graph.add_conditional_edges("extract", lambda s: "repair" if s["extraction"]["status"] == "repair" else "validate",
                                ["repair", "validate"])
    graph.add_edge("repair", "validate")
    graph.add_conditional_edges("validate", lambda s: "recheck" if s["validation"]["status"] == "recheck" else "approve",
                                ["recheck", "approve"])
    graph.add_edge("recheck", "approve")
    graph.add_edge("approve", "critique")
    graph.add_conditional_edges("critique", lambda s: "refresh" if s["decision"]["recommendation"] == "recheck" else END,
                                ["refresh", END])
    graph.add_edge("refresh", "approve")
    return graph.compile()


def dispatch():
    return workflow().invoke({}, {"recursion_limit": 12})


if __name__ == "__main__":
    result = dispatch()
    print(json.dumps({"op": "finish", "input": result["decision"]}), flush=True)
