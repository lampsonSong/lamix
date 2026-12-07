import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from temporalio.client import Client
from temporalio.worker import Worker
from src.durable.workflow import AgentTaskWorkflow
from src.durable.activities import decide, execute_tool, notify


class TemporalRuntime:
    def __init__(self, config):
        self.config = config
        self.client = None
        self.worker = None
        self.runner = None
        self.pool = ThreadPoolExecutor(max_workers=4)

    async def start(self):
        self.client = await Client.connect(self.config.get('address', 'localhost:7233'),
                                           namespace=self.config.get('namespace', 'default'))
        self.worker = Worker(self.client, task_queue=self.config.get('task_queue', 'lamix-background'),
                             workflows=[AgentTaskWorkflow], activities=[decide, execute_tool, notify],
                             activity_executor=self.pool,
                             graceful_shutdown_timeout=timedelta(seconds=5))
        self.runner = asyncio.create_task(self.worker.run())

    async def stop(self):
        if self.worker:
            await self.worker.shutdown()
        if self.runner:
            await self.runner
        self.pool.shutdown(wait=False, cancel_futures=True)

    async def submit(self, task):
        await self.client.start_workflow(AgentTaskWorkflow.run, task, id=task['task_id'],
                                        task_queue=self.config.get('task_queue', 'lamix-background'))

    async def cancel(self, task_id):
        await self.client.get_workflow_handle(task_id).cancel()
        return True

    async def list(self):
        rows = []
        async for item in self.client.list_workflows('WorkflowType = "AgentTaskWorkflow"', page_size=50):
            rows.append({'task_id': item.id, 'status': item.status.name.lower(), 'prompt': '', 'channel': 'temporal'})
            if len(rows) >= 50:
                break
        return rows
