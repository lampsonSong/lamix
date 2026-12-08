from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, is_cancelled_exception

# Recovery contract knobs, documented in docs/temporal.md.
# Model decisions are idempotent, so a lost worker is retried on the next one.
DECIDE_HEARTBEAT_TIMEOUT = timedelta(seconds=30)
DECIDE_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), backoff_coefficient=2.0,
                           maximum_interval=timedelta(seconds=60), maximum_attempts=3)
# Tools may have external effects: a retry only happens when the previous attempt
# provably never started a subprocess (see activities.execute_tool).
TOOL_HEARTBEAT_TIMEOUT = timedelta(seconds=15)
TOOL_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), backoff_coefficient=2.0,
                         maximum_interval=timedelta(seconds=60), maximum_attempts=3,
                         non_retryable_error_types=['ToolSideEffectUncertain'])
# One attempt for the answer, to avoid duplicate messages.
NOTIFY_RETRY = RetryPolicy(maximum_attempts=1)
# Failure notices are cheap to duplicate and must reach the owner.
FAILURE_NOTIFY_RETRY = RetryPolicy(initial_interval=timedelta(seconds=2),
                                   backoff_coefficient=2.0, maximum_attempts=3)


def _failure_text(task: dict, exc: BaseException) -> str:
    """Owner-facing failure notice; keeps the deepest cause, not the wrapper."""
    cause = exc
    while getattr(cause, 'cause', None) is not None:
        cause = cause.cause
    reason = f'{type(cause).__name__}: {cause}'.strip()
    task_id = task.get('task_id', 'unknown')
    return (f'❌ 后台任务失败\n'
            f'Task ID: {task_id}\n'
            f'原因: {reason[:500]}\n'
            f'排查: Temporal UI 搜 workflow {task_id}')


@workflow.defn
class AgentTaskWorkflow:
    def __init__(self):
        self.state = 'pending'
        self.step = 0
        self.notice_delivered = None

    @workflow.query
    def status(self) -> dict:
        return {'status': self.state, 'step': self.step,
                'notice_delivered': self.notice_delivered}

    @workflow.run
    async def run(self, task: dict) -> str:
        self.state = 'running'
        try:
            return await self._drive(task)
        except BaseException as exc:
            # A cancelled task was stopped on purpose: stay quiet.
            if is_cancelled_exception(exc):
                self.state = 'cancelled'
                raise
            self.state = 'failed'
            await self._report_failure(task, exc)
            raise

    async def _drive(self, task: dict) -> str:
        messages = task['messages']
        for self.step in range(task.get('max_steps', 50)):
            decision = await workflow.execute_activity(
                'lamix_decide', {'messages': messages, 'channel': task['platform']},
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=DECIDE_HEARTBEAT_TIMEOUT,
                retry_policy=DECIDE_RETRY,
            )
            messages = decision['messages']
            if not decision['calls']:
                result = decision['content']
                self.state = 'notifying'
                await workflow.execute_activity(
                    'lamix_notify', {'task': task, 'result': result},
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=NOTIFY_RETRY,
                )
                self.state = 'completed'
                return result
            for call in decision['calls']:
                # Unknown tools may have external effects: never blindly retry.
                output = await workflow.execute_activity(
                    'lamix_tool', call,
                    heartbeat_timeout=TOOL_HEARTBEAT_TIMEOUT,
                    start_to_close_timeout=timedelta(minutes=10),
                    retry_policy=TOOL_RETRY,
                )
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output[:8000]})
        self.state = 'limit_reached'
        raise ApplicationError('Task reached max_steps; inspect history before starting another task',
                               non_retryable=True)

    async def _report_failure(self, task: dict, exc: BaseException) -> None:
        """Best effort: a lost notice must not replace the original failure."""
        try:
            await workflow.execute_activity(
                'lamix_notify',
                {'task': task, 'result': _failure_text(task, exc), 'failed': True},
                start_to_close_timeout=timedelta(seconds=60),
                schedule_to_close_timeout=timedelta(seconds=120),
                retry_policy=FAILURE_NOTIFY_RETRY,
            )
            self.notice_delivered = True
        except BaseException as notify_exc:
            if is_cancelled_exception(notify_exc):
                raise
            self.notice_delivered = False
            try:
                workflow.logger.warning('Failure notice for %s was not delivered: %s',
                                        task.get('task_id'), notify_exc)
            except Exception:
                pass  # logging outside the workflow event loop must not mask the failure
