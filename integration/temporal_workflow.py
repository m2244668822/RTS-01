"""Deterministic Temporal workflow definition."""
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy

@workflow.defn
class FixtureWorkflow:
    @workflow.run
    async def run(self, root: str, run_id: str) -> dict:
        return await workflow.execute_activity(
            "graph_activity", args=[root, run_id],
            start_to_close_timeout=timedelta(seconds=15),
            schedule_to_close_timeout=timedelta(seconds=90),
            retry_policy=RetryPolicy(maximum_attempts=4))
