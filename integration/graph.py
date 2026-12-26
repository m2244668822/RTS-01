"""LangGraph and local OpenTelemetry instrumentation."""
from pathlib import Path
from typing import TypedDict
from langgraph.graph import StateGraph, START, END
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from src.rts01_contract import run_contract
from .evidence import observe, accepted

class State(TypedDict, total=False):
    evidence: dict
    observation: dict

def run_graph(root: str) -> dict:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("rts01.synthetic")
    path = Path(root)
    def execute(state: State):
        with tracer.start_as_current_span("fixture.execute"):
            return {"evidence": run_contract(path)}
    def readback(state: State):
        with tracer.start_as_current_span("fixture.readback"):
            observed = observe(path, state["evidence"])
            if not accepted(observed):
                raise ValueError("readback rejected")
            return {"observation": observed}
    g = StateGraph(State)
    g.add_node("execute", execute)
    g.add_node("readback", readback)
    g.add_edge(START, "execute")
    g.add_edge("execute", "readback")
    g.add_edge("readback", END)
    try:
        with tracer.start_as_current_span("fixture.graph"):
            state = g.compile().invoke({})
        return {"observation": state["observation"], "span_count": len(exporter.get_finished_spans())}
    finally:
        provider.shutdown()
