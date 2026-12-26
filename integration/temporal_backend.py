"""Temporal backend; local development service only."""
import asyncio
from datetime import timedelta
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.worker import Worker

@activity.defn
async def execute_step(root: str) -> dict:
    from .graph import run_graph
    return await asyncio.to_thread(run_graph, root)

@workflow.defn
class FixtureWorkflow:
    @workflow.run
    async def run(self, root: str) -> dict:
        return await workflow.execute_activity(
            "execute_step", root, schedule_to_close_timeout=timedelta(seconds=30)
        )

async def run(root, run_id: str) -> dict:
    client = await Client.connect("127.0.0.1:7233")
    queue = "rts01-fixture-" + run_id
    async with Worker(client, task_queue=queue, workflows=[FixtureWorkflow], activities=[execute_step]):
        return await client.execute_workflow(FixtureWorkflow.run, str(root), id=run_id, task_queue=queue,
            execution_timeout=timedelta(seconds=45))
