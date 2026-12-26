"""Checkpointed LangGraph with local OpenTelemetry spans."""
import os
import time
from typing import TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.sqlite import SqliteSaver
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from .store import Store, owner_for

class State(TypedDict, total=False):
    run_id: str
    contract: dict
    result: dict
    receipt: dict

def run_graph(root, run_id):
    store = Store(root)
    owner = owner_for(run_id)
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("rts01.fixture")
    def plan(state):
        with tracer.start_as_current_span("fixture.enqueue"):
            store.event(run_id, "plan")
            contract = store.enqueue(run_id)
        return {"run_id": run_id, "contract": contract}
    def prepare(state):
        with tracer.start_as_current_span("fixture.claim"):
            store.event(run_id, "prepare")
            store.claim(run_id, owner)
        return {"run_id": run_id}
    def execute(state):
        with tracer.start_as_current_span("fixture.execute"):
            store.event(run_id, "execute")
            contract = state["contract"]
            result = {"schema": "rts01.synthetic.v2", "run_id": run_id, "owner": owner,
                      "task_id": contract["task_id"], "correlation_id": contract["correlation_id"],
                      "operation": "fixture.transform",
                      "output": {"value": "rts-01".upper(), "transformed": True}}
            return {"result": result}
    def publish(state):
        # Opt-in test barrier, restricted to the fixture state directory.
        if os.environ.get("RTS01_TEST_PAUSE") == "1":
            from pathlib import Path
            (Path(root) / (run_id + ".paused")).write_text("ready", encoding="utf-8")
            time.sleep(90)
            raise RuntimeError("test barrier timed out")
        with tracer.start_as_current_span("fixture.publish"):
            store.event(run_id, "publish")
            store.publish(run_id, owner, state["result"])
        return {"run_id": run_id}
    def verify(state):
        with tracer.start_as_current_span("fixture.readback"):
            store.event(run_id, "verify")
            return {"receipt": store.verify(run_id, owner)}
    builder = StateGraph(State)
    for name, fn in (("plan", plan), ("prepare", prepare), ("execute", execute), ("publish", publish), ("verify", verify)):
        builder.add_node(name, fn)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "prepare")
    builder.add_edge("prepare", "execute")
    builder.add_edge("execute", "publish")
    builder.add_edge("publish", "verify")
    builder.add_edge("verify", END)
    from pathlib import Path
    try:
        with SqliteSaver.from_conn_string(str(Path(root) / "checkpoints.sqlite")) as saver:
            graph = builder.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": run_id}}
            snapshot = graph.get_state(config)
            if snapshot.values:
                state = graph.invoke(None, config, durability="sync") if snapshot.next else snapshot.values
            else:
                state = graph.invoke({"run_id": run_id}, config, durability="sync")
            receipt = state["receipt"]
        receipt = {**receipt, "local_spans": len(exporter.get_finished_spans())}
        return receipt
    finally:
        provider.shutdown()
