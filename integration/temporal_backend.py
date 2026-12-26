"""Temporal adapter using an explicitly local development service."""
from datetime import timedelta
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker
from .temporal_workflow import FixtureWorkflow

@activity.defn
async def graph_activity(root: str, run_id: str) -> dict:
    import asyncio
    from .graph import run_graph
    return await asyncio.to_thread(run_graph, root, run_id)

async def run(root, run_id, address="127.0.0.1:7233"):
    if not address.startswith("127.0.0.1:") or not address.split(":")[-1].isdigit():
        raise ValueError("only loopback Temporal service is permitted")
    client = await Client.connect(address)
    queue = "rts01-fixture"
    async with Worker(client, task_queue=queue, workflows=[FixtureWorkflow], activities=[graph_activity]):
        try:
            handle = await client.start_workflow(
                FixtureWorkflow.run, args=[str(root), run_id], id="rts01-" + run_id,
                task_queue=queue, id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                execution_timeout=timedelta(seconds=120))
        except WorkflowAlreadyStartedError:
            handle = client.get_workflow_handle("rts01-" + run_id)
        return await handle.result()
