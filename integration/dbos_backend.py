"""DBOS durable workflow adapter. One process owns a local SQLite system DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from dbos import DBOS, SetWorkflowID
from .graph import run_graph

@DBOS.step()
def graph_step(root, run_id):
    return run_graph(root, run_id)

@DBOS.workflow()
def workflow(root, run_id):
    return graph_step(root, run_id)

@contextmanager
def runtime(root):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    DBOS(config={"name": "rts01-fixture", "system_database_url":
                "sqlite:///" + (root / "dbos.sqlite").as_posix(),
                "executor_id": "rts01-local", "log_level": "ERROR", "console_log_level": "ERROR",
                "enable_otlp": False})
    DBOS.launch()
    try:
        yield root
    finally:
        DBOS.destroy()

def invoke(root, run_id):
    with SetWorkflowID("rts01-" + run_id):
        return workflow(str(root), run_id)

def run(root, run_id):
    with runtime(root) as state:
        return invoke(state, run_id)

def run_concurrent(root, run_id):
    """Exercise duplicate submissions inside one SQLite-backed executor."""
    with runtime(root) as state, ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(lambda _: invoke(state, run_id), range(4)))
