from datetime import timedelta
import json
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

# Step budget across the full Continue-As-New chain (tracked via task['step_offset']).
# Previously DEFAULT_MAX_STEPS=200 was never reachable because every step wrote the full
# messages list twice into Temporal history (decide input + decide output), growing
# quadratically to >50MB at ~72 steps (~143 activities) where Temporal history-service
# forcefully Terminated the workflow without running except/lamix_notify.
DEFAULT_MAX_STEPS = 200
# Start nudging the agent to wrap up this many steps before the hard limit.
WRAP_UP_STEPS = 6
# Trailing messages the final progress report sees; older tool output is dropped
# so the report call fits even when the full history does not.
WRAP_UP_CONTEXT_MESSAGES = 40

# Continue-As-New thresholds: rollover well below Temporal's 50MB history limit & 512KB payload warning.
CONTINUE_AS_NEW_HISTORY_BYTES = 25 * 1024 * 1024
CONTINUE_AS_NEW_HISTORY_EVENTS = 2000
CONTINUE_AS_NEW_STEPS_PER_RUN = 40
MAX_CARRY_MESSAGES_BYTES = 240_000
CARRY_TAIL_MESSAGES = 36

WRAP_UP_NUDGE = ('⚠️ 系统提醒：这是后台任务，还剩 {left} 步就到步数上限。'
                 '不要再启动新的长耗时步骤；把手头这一步收尾，然后直接汇报：'
                 '已完成什么、当前卡在哪、下一步建议。')
WRAP_UP_PROMPT = ('步数已用完。不要调用任何工具。'
                  '根据上面的记录写一份进度汇报：① 已完成什么（带关键数字和路径）'
                  '② 当前卡在哪一步、有报错就贴原文 ③ 下一步建议。'
                  '没做过的事不要写。')


def _tool_call_ids(message: dict) -> list:
    return [tc.get('id') for tc in (message.get('tool_calls') or []) if tc.get('id')]


def _pairable(messages: list) -> list:
    """Drop messages whose tool_calls / tool results lost their partner."""
    out = messages
    changed = True
    while changed:
        changed = False
        wanted = {i for m in out if m.get('role') == 'assistant' for i in _tool_call_ids(m)}
        have = {m.get('tool_call_id') for m in out if m.get('role') == 'tool'}
        kept = [m for m in out
                if not (m.get('role') == 'tool' and m.get('tool_call_id') not in wanted)
                and not (m.get('role') == 'assistant'
                         and any(i not in have for i in _tool_call_ids(m)))]
        if len(kept) != len(out):
            out, changed = kept, True
    return out


def _wrap_up_context(messages: list) -> list:
    """The task statement plus the latest turns, trimmed and pairable."""
    head = messages[:2]
    tail = _pairable(messages[2:][-WRAP_UP_CONTEXT_MESSAGES:])
    return head + tail


def _messages_byte_size(messages: list) -> int:
    return len(json.dumps(messages, ensure_ascii=False).encode('utf-8'))


def _compact_for_continue(messages: list, next_step: int) -> list:
    """Keep Continue-As-New input well below Temporal's single-payload warning/error limit."""
    if _messages_byte_size(messages) <= MAX_CARRY_MESSAGES_BYTES:
        return messages
    head = messages[:2]
    body = messages[2:]
    checkpoint = {
        'role': 'user',
        'content': (
            f'[系统 Continue-As-New 续跑检查点：已完成前 {next_step} 步，早期工具输出已折叠以控制 history 体积。'
            '请依据最近上下文及磁盘上已落盘的产物继续推进，不要重复执行已完成的步骤。]'
        ),
    }
    for tail_len in (CARRY_TAIL_MESSAGES, 24, 14, 8):
        candidate = head + [checkpoint] + _pairable(body[-tail_len:])
        if _messages_byte_size(candidate) <= MAX_CARRY_MESSAGES_BYTES:
            return candidate
    return head + [checkpoint]


def _should_continue_as_new(steps_in_run: int, max_steps_per_run: int = CONTINUE_AS_NEW_STEPS_PER_RUN) -> bool:
    """Check Temporal server hint, history byte size, event count, and per-run step cap."""
    if steps_in_run >= max_steps_per_run:
        return True
    try:
        info = workflow.info()
    except Exception:
        return False
    suggest_fn = getattr(info, 'is_continue_as_new_suggested', None)
    if callable(suggest_fn) and suggest_fn():
        return True
    size_fn = getattr(info, 'get_current_history_size', None)
    if callable(size_fn) and (size_fn() or 0) >= CONTINUE_AS_NEW_HISTORY_BYTES:
        return True
    len_fn = getattr(info, 'get_current_history_length', None)
    if callable(len_fn) and (len_fn() or 0) >= CONTINUE_AS_NEW_HISTORY_EVENTS:
        return True
    return False


def _is_continue_as_new_exc(exc: BaseException) -> bool:
    continue_cls = getattr(workflow, 'ContinueAsNewError', None)
    return continue_cls is not None and isinstance(exc, continue_cls)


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
            # Continue-As-New raises ContinueAsNewError (a BaseException): must propagate cleanly!
            if _is_continue_as_new_exc(exc):
                self.state = 'continued_as_new'
                raise
            # A cancelled task was stopped on purpose: stay quiet.
            if is_cancelled_exception(exc):
                self.state = 'cancelled'
                raise
            self.state = 'failed'
            # The step-limit path already delivered a progress report: one notice is enough.
            if not self.notice_delivered:
                await self._report_failure(task, exc)
            raise

    async def _drive(self, task: dict) -> str:
        messages = list(task['messages'])
        max_steps = int(task.get('max_steps') or DEFAULT_MAX_STEPS)
        step_offset = int(task.get('step_offset') or 0)
        per_run_cap = int(task.get('continue_as_new_steps') or CONTINUE_AS_NEW_STEPS_PER_RUN)
        nudged = bool(task.get('nudged') or False)
        steps_in_run = 0

        for self.step in range(step_offset, max_steps):
            left = max_steps - self.step
            if left <= WRAP_UP_STEPS and not nudged:
                nudged = True
                messages = messages + [{'role': 'user', 'content': WRAP_UP_NUDGE.format(left=left)}]
            decision = await workflow.execute_activity(
                'lamix_decide', {'messages': messages, 'channel': task['platform']},
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=DECIDE_HEARTBEAT_TIMEOUT,
                retry_policy=DECIDE_RETRY,
            )
            if 'assistant_message' in decision:
                base_msgs = decision.get('sanitized_messages')
                messages = list(base_msgs if base_msgs is not None else messages) + [decision['assistant_message']]
            else:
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

            steps_in_run += 1
            if (self.step + 1) < max_steps and _should_continue_as_new(steps_in_run, per_run_cap):
                next_task = {
                    **task,
                    'messages': _compact_for_continue(messages, self.step + 1),
                    'step_offset': self.step + 1,
                    'nudged': nudged,
                    'continued_count': int(task.get('continued_count') or 0) + 1,
                }
                workflow.continue_as_new(next_task)

        return await self._report_progress(task, messages, max_steps)

    async def _report_progress(self, task: dict, messages: list, max_steps: int) -> str:
        """The step budget ran out: hand over what was learned, then fail loudly.

        The workflow still ends as Failed (the task did not finish), but the owner
        gets one progress report instead of a bare failure notice.
        """
        self.state = 'limit_reached'
        try:
            final = await workflow.execute_activity(
                'lamix_decide',
                {'messages': _wrap_up_context(messages) + [{'role': 'user', 'content': WRAP_UP_PROMPT}],
                 'channel': task['platform'], 'final': True},
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=DECIDE_HEARTBEAT_TIMEOUT,
                retry_policy=DECIDE_RETRY,
            )
        except BaseException as exc:
            if is_cancelled_exception(exc):
                raise
            raise ApplicationError(f'Task reached max_steps ({max_steps}) and the progress report '
                                   f'could not be written: {exc}', non_retryable=True) from exc
        result = (f'⚠️ 后台任务未完成：已到步数上限（{max_steps} 步）。以下是当前进度：\n\n'
                  + (final.get('content') or '（模型没有给出进度总结，请到 Temporal UI 看 history）'))
        await workflow.execute_activity(
            'lamix_notify', {'task': task, 'result': result},
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=NOTIFY_RETRY,
        )
        self.notice_delivered = True
        raise ApplicationError(f'Task reached max_steps ({max_steps}); progress report delivered',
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
