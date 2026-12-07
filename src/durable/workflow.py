from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError


@workflow.defn
class AgentTaskWorkflow:
    def __init__(self):
        self.state = 'pending'
        self.step = 0

    @workflow.query
    def status(self) -> dict:
        return {'status': self.state, 'step': self.step}

    @workflow.run
    async def run(self, task: dict) -> str:
        self.state = 'running'
        messages = task['messages']
        for self.step in range(task.get('max_steps', 50)):
            decision = await workflow.execute_activity(
                'lamix_decide', {'messages': messages, 'channel': task['platform']},
                start_to_close_timeout=timedelta(minutes=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            messages = decision['messages']
            if not decision['calls']:
                result = decision['content']
                self.state = 'notifying'
                await workflow.execute_activity(
                    'lamix_notify', {'task': task, 'result': result},
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                self.state = 'completed'
                return result
            for call in decision['calls']:
                # Unknown tools may have external effects: never blindly retry.
                output = await workflow.execute_activity(
                    'lamix_tool', call,
                    heartbeat_timeout=timedelta(seconds=15),
                    start_to_close_timeout=timedelta(minutes=10),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output[:8000]})
        self.state = 'limit_reached'
        raise ApplicationError('Task reached max_steps; inspect history before starting another task', non_retryable=True)
