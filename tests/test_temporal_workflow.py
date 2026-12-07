"""Integration tests with a real local Temporal service, no model calls."""
import pytest
pytest.importorskip("temporalio")
import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from src.durable.workflow import AgentTaskWorkflow


def test_worker_restart_preserves_completed_step():
    async def run():
        counts = {'decide': 0, 'tool': 0, 'notify': 0}
        @activity.defn(name='lamix_decide')
        async def decide(data: dict) -> dict:
            counts['decide'] += 1
            if len(data['messages']) == 1:
                return {'messages': data['messages'], 'content': '', 'calls':[{'id':'one','name':'read','raw_arguments':'{}'}]}
            return {'messages':data['messages'],'content':'done','calls':[]}
        @activity.defn(name='lamix_tool')
        async def tool(call: dict) -> str:
            counts['tool'] += 1
            return 'read complete'
        @activity.defn(name='lamix_notify')
        async def notify(data: dict):
            counts['notify'] += 1
        async with await WorkflowEnvironment.start_local() as env:
            queue = 'test-' + uuid.uuid4().hex
            gate = asyncio.Event()
            original_tool = tool
            @activity.defn(name='lamix_tool')
            async def waiting_tool(call: dict) -> str:
                await gate.wait()
                return await original_tool(call)
            async with Worker(env.client, task_queue=queue, activities=[decide,waiting_tool,notify]):
                async with Worker(env.client, task_queue=queue, workflows=[AgentTaskWorkflow]):
                    h = await env.client.start_workflow(AgentTaskWorkflow.run,
                        {'messages':[{'role':'user','content':'test'}], 'platform':'cli'},
                        id=queue, task_queue=queue)
                    for _ in range(100):
                        if counts['decide'] == 1:
                            break
                        await asyncio.sleep(.1)
                    assert counts['decide'] == 1
                    await asyncio.sleep(.2)
                async with Worker(env.client, task_queue=queue, workflows=[AgentTaskWorkflow]):
                    gate.set()
                    assert await asyncio.wait_for(h.result(), 30) == 'done'
            assert counts == {'decide':2,'tool':1,'notify':1}
    asyncio.run(run())


def test_cancel_propagates_to_running_activity():
    async def run():
        started, cancelled = asyncio.Event(), asyncio.Event()
        @activity.defn(name='lamix_decide')
        async def decide(data: dict) -> dict:
            return {'messages':data['messages'],'calls':[{'id':'c','name':'wait','raw_arguments':'{}'}],'content':''}
        @activity.defn(name='lamix_tool')
        async def tool(data: dict) -> str:
            started.set()
            try:
                while True:
                    activity.heartbeat()
                    await asyncio.sleep(.05)
            finally:
                cancelled.set()
        async with await WorkflowEnvironment.start_local() as env:
            queue='cancel-'+uuid.uuid4().hex
            async with Worker(env.client,task_queue=queue,workflows=[AgentTaskWorkflow],activities=[decide,tool],max_heartbeat_throttle_interval=timedelta(milliseconds=100)):
                h=await env.client.start_workflow(AgentTaskWorkflow.run,{'messages':[],'platform':'cli'},id=queue,task_queue=queue)
                await asyncio.wait_for(started.wait(),10)
                await h.cancel()
                await asyncio.wait_for(cancelled.wait(),10)
                from temporalio.client import WorkflowFailureError
                import pytest
                with pytest.raises(WorkflowFailureError):
                    await h.result()
    asyncio.run(run())
