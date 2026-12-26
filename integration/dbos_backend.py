"""DBOS backend for the bounded synthetic graph."""
from pathlib import Path
from dbos import DBOS, SetWorkflowID
from .graph import run_graph

@DBOS.step()
def execute_step(root: str) -> dict:
    return run_graph(root)

@DBOS.workflow()
def fixture_workflow(root: str) -> dict:
    return execute_step(root)

def run(root: Path, run_id: str) -> dict:
    DBOS(config={"name": "rts01-fixture", "system_database_url": "sqlite:///" + str(root / "dbos.sqlite")})
    DBOS.launch()
    try:
        with SetWorkflowID(run_id):
            return fixture_workflow(str(root))
    finally:
        DBOS.destroy()
