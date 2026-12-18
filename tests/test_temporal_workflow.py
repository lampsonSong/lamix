"""Integration tests with a real local Temporal service, no model calls."""
import pytest
pytest.importorskip("temporalio")
import asyncio
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from src.durable.workflow import AgentTaskWorkflow, DECIDE_HEARTBEAT_TIMEOUT


@workflow.defn
class PulseProbeWorkflow:
    """Runs one long blocking sync activity with a short heartbeat timeout."""

    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            'pulse_probe', start_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=3),
            retry_policy=RetryPolicy(maximum_attempts=1))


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


def test_decide_heartbeats_and_retries_after_worker_loss():
    """A lost worker must be noticed by heartbeat and retried on the next one."""
    async def run():
        attempts = []
        @activity.defn(name='lamix_decide')
        async def decide(data: dict) -> dict:
            attempts.append(activity.info().attempt)
            assert activity.info().heartbeat_timeout == DECIDE_HEARTBEAT_TIMEOUT
            if len(attempts) == 1:
                raise RuntimeError('worker went away mid model call')
            return {'messages': data['messages'], 'calls': [], 'content': 'recovered'}
        @activity.defn(name='lamix_notify')
        async def notify(data: dict):
            pass
        async with await WorkflowEnvironment.start_local() as env:
            queue = 'retry-' + uuid.uuid4().hex
            async with Worker(env.client, task_queue=queue, workflows=[AgentTaskWorkflow],
                              activities=[decide, notify]):
                h = await env.client.start_workflow(AgentTaskWorkflow.run,
                    {'task_id': 'bg_retry', 'messages': [{'role': 'user', 'content': 'x'}],
                     'platform': 'cli', 'chat_id': 'c'},
                    id=queue, task_queue=queue)
                assert await asyncio.wait_for(h.result(), 60) == 'recovered'
        assert attempts == [1, 2]
    asyncio.run(run())


def test_blocking_sync_activity_keeps_heartbeating():
    """The real decide activity blocks a pool thread; its pulse must reach the server."""
    from src.durable.activities import _heartbeat_pulse
    async def run():
        @activity.defn(name='pulse_probe')
        def probe() -> str:
            with _heartbeat_pulse(interval=0.5, details={'stage': 'blocking'}):
                time.sleep(6)
            return 'alive'
        async with await WorkflowEnvironment.start_local() as env:
            queue = 'pulse-' + uuid.uuid4().hex
            async with Worker(env.client, task_queue=queue, workflows=[PulseProbeWorkflow],
                              activities=[probe],
                              activity_executor=ThreadPoolExecutor(max_workers=2),
                              max_heartbeat_throttle_interval=timedelta(milliseconds=100)):
                h = await env.client.start_workflow(PulseProbeWorkflow.run, id=queue, task_queue=queue)
                assert await asyncio.wait_for(h.result(), 40) == 'alive'
    asyncio.run(run())


def test_activity_failure_notifies_owner_before_failing():
    """Silent loss was the reported bug: a failed task must still reach the owner."""
    async def run():
        sent = []
        @activity.defn(name='lamix_decide')
        async def decide(data: dict) -> dict:
            raise ApplicationError('model unavailable', non_retryable=True)
        @activity.defn(name='lamix_notify')
        async def notify(data: dict):
            sent.append(data)
        async with await WorkflowEnvironment.start_local() as env:
            queue = 'fail-' + uuid.uuid4().hex
            async with Worker(env.client, task_queue=queue, workflows=[AgentTaskWorkflow],
                              activities=[decide, notify]):
                h = await env.client.start_workflow(AgentTaskWorkflow.run,
                    {'task_id': 'bg_fail', 'messages': [{'role': 'user', 'content': 'x'}],
                     'platform': 'cli', 'chat_id': 'c'},
                    id=queue, task_queue=queue)
                from temporalio.client import WorkflowFailureError
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(h.result(), 60)
        assert len(sent) == 1
        assert sent[0]['failed'] is True
        assert 'bg_fail' in sent[0]['result']
        assert 'model unavailable' in sent[0]['result']
    asyncio.run(run())


def test_tool_attempt_that_already_ran_is_never_rerun():
    """The retry guard reads the pid from heartbeat details and refuses a rerun."""
    from src.durable.activities import _previous_pid, _is_tool_runner

    class FakeInfo:
        def __init__(self, details):
            self.heartbeat_details = details

    assert _previous_pid(FakeInfo([{'pid': 4321}])) == 4321
    assert _previous_pid(FakeInfo([])) is None
    assert _previous_pid(FakeInfo([{'stage': 'model'}])) is None
    assert _previous_pid(FakeInfo(None)) is None
    # This process is pytest, never one of our tool subprocesses.
    assert not _is_tool_runner(os.getpid())


def test_step_limit_delivers_progress_report_instead_of_bare_failure():
    """A task that polls until the step budget runs out must still hand over what it learned."""
    async def run():
        sent, seen = [], []

        @activity.defn(name='lamix_decide')
        async def decide(data: dict) -> dict:
            seen.append(data)
            if data.get('final'):
                return {'messages': data['messages'], 'calls': [], 'content': '进度：挖掘完成，重训完成'}
            # Never finishes on its own, like a task polling a long job.
            return {'messages': data['messages'], 'content': '',
                    'calls': [{'id': f'c{len(seen)}', 'name': 'poll', 'raw_arguments': '{}'}]}

        @activity.defn(name='lamix_tool')
        async def tool(call: dict) -> str:
            return 'still running'

        @activity.defn(name='lamix_notify')
        async def notify(data: dict):
            sent.append(data)

        async with await WorkflowEnvironment.start_local() as env:
            queue = 'limit-' + uuid.uuid4().hex
            async with Worker(env.client, task_queue=queue, workflows=[AgentTaskWorkflow],
                              activities=[decide, tool, notify]):
                h = await env.client.start_workflow(AgentTaskWorkflow.run,
                    {'task_id': 'bg_limit', 'max_steps': 4,
                     'messages': [{'role': 'user', 'content': 'poll the job'}],
                     'platform': 'cli', 'chat_id': 'c'},
                    id=queue, task_queue=queue)
                from temporalio.client import WorkflowFailureError
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(h.result(), 60)
        assert len(sent) == 1                        # one report, no second failure notice
        assert 'failed' not in sent[0]
        assert '未完成' in sent[0]['result'] and '挖掘完成' in sent[0]['result']
        finals = [d for d in seen if d.get('final')]
        assert len(seen) == 5 and len(finals) == 1   # 4 polling steps, then one report
        assert finals[0]['messages'][0]['content'] == 'poll the job'
        for d in seen:
            if d.get('final'):
                continue
            nudges = [m for m in d['messages'] if '步数上限' in (m.get('content') or '')]
            assert len(nudges) == 1                  # injected once, never stacked per step
    asyncio.run(run())


def test_wrap_up_context_keeps_only_paired_tool_calls():
    from src.durable.workflow import _wrap_up_context
    head = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'task'}]
    orphan = {'role': 'tool', 'tool_call_id': 'gone', 'content': 'x'}
    partial = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'a'}, {'id': 'b'}]}
    result_a = {'role': 'tool', 'tool_call_id': 'a', 'content': 'x'}
    paired = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c'}]}
    result_c = {'role': 'tool', 'tool_call_id': 'c', 'content': 'x'}
    assert _wrap_up_context(head + [orphan, partial, result_a]) == head
    assert _wrap_up_context(head + [orphan, paired, result_c]) == head + [paired, result_c]


def test_final_decision_offers_no_tools():
    """The wrap-up report must not be able to call tools."""
    from src.durable import SESSION_ONLY_TOOLS
    from src.durable.activities import _schemas
    assert _schemas(True) is None
    names = {s['function']['name'] for s in _schemas(False)}
    assert names and not (names & set(SESSION_ONLY_TOOLS))
