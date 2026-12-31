"""Non-deterministic work stays outside workflow replay."""
import contextvars
import os
import signal
import subprocess
import threading
from contextlib import contextmanager
from temporalio import activity
from temporalio.exceptions import ApplicationError

from src.durable import SESSION_ONLY_TOOLS

# Rerunning a tool whose previous attempt already ran can duplicate external effects.
TOOL_UNCERTAIN = 'ToolSideEffectUncertain'
# Cap tool result payload BEFORE it enters Temporal ActivityTaskCompleted history.
MAX_ACTIVITY_TOOL_OUTPUT_CHARS = 8000


@contextmanager
def _heartbeat_pulse(interval: float = 5.0, details=None):
    """Heartbeat from a helper thread while blocking work owns the activity thread.

    A sync activity runs in the worker pool, so a model call can block for minutes
    without yielding. Without a pulse a killed worker is only noticed after
    start_to_close_timeout; with one the server retries on the next worker.
    """
    context = contextvars.copy_context()
    stop = threading.Event()

    def pulse():
        while not stop.wait(interval):
            try:
                if details is None:
                    context.run(activity.heartbeat)
                else:
                    context.run(activity.heartbeat, details)
            except Exception:
                return  # activity finished, cancelled, or the worker is shutting down

    thread = threading.Thread(target=pulse, daemon=True, name='lamix-heartbeat')
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def _previous_pid(info) -> int | None:
    """pid of the tool subprocess started by an earlier attempt of this activity."""
    for item in info.heartbeat_details or ():
        if isinstance(item, dict) and isinstance(item.get('pid'), int):
            return item['pid']
    return None


def _is_tool_runner(pid: int) -> bool:
    """True only when pid is still one of our tool subprocesses (guards pid reuse)."""
    try:
        out = subprocess.run(['ps', '-p', str(pid), '-o', 'command='],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False
    return 'src.durable.tool_runner' in out


def _kill_process_group(pid: int) -> None:
    try:
        if os.name == 'posix':
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _schemas(final: bool = False):
    """Tool schemas for one decision. The wrap-up report (step budget exhausted) gets none."""
    if final:
        return None
    from src.core import tools
    return [s for s in tools.get_all_schemas() if s['function']['name'] not in SESSION_ONLY_TOOLS]


@activity.defn(name='lamix_decide')
def decide(data: dict) -> dict:
    from src.core.config import load_config
    from src.core.session import build_llm_clients
    from src.core.agent import Agent
    from dataclasses import asdict
    input_messages = list(data['messages'])
    with _heartbeat_pulse(details={'stage': 'model'}):
        # 后台任务也要能 fallback：以前这里只建主模型（Agent(llm, adapter)），主模型限流 / 超时就整条链失败
        # （12-30 GLM 周限额后 bg_182927_* 两条任务第一轮 decide 就死）。
        config = load_config()
        primary_llm, primary_adapter, primary_name, _cw, llm_clients = build_llm_clients(config, channel=data['channel'])
        fallback_models = [(cw['llm'], cw['adapter']) for name, cw in llm_clients.items() if name != primary_name]
        primary_llm.messages = list(input_messages)
        agent = Agent(primary_llm, primary_adapter, fallback_models=fallback_models)
        response = agent._chat_with_fallback(tools=_schemas(bool(data.get('final'))))
    parsed = agent.adapter.parse_response(response)
    assistant_msg = response.choices[0].message.model_dump(exclude_none=True)
    # Slim return payload: only return assistant_message (~1KB) instead of echoing the full
    # 300KB+ messages history back into ActivityTaskCompleted (cuts Temporal history growth in half).
    out = {
        'assistant_message': assistant_msg,
        'calls': [asdict(c) for c in parsed.tool_calls],
        'content': parsed.content or '',
    }
    if agent.llm.messages != input_messages:
        out['sanitized_messages'] = agent.llm.messages
    return out


@activity.defn(name='lamix_tool')
async def execute_tool(call: dict) -> str:
    import asyncio
    import json
    import sys
    from pathlib import Path
    previous = _previous_pid(activity.info())
    if previous is not None:
        # An earlier attempt already started this tool: kill the orphan we own,
        # but never rerun a tool whose side effects are unknown.
        orphan = _is_tool_runner(previous)
        if orphan:
            _kill_process_group(previous)
        raise ApplicationError(
            f'Tool {call["name"]} already ran as pid {previous} in an earlier attempt '
            f'({"killed the leftover process" if orphan else "process already gone"}); '
            'it was not rerun because its side effects are unknown',
            type=TOOL_UNCERTAIN, non_retryable=True)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'src.durable.tool_runner',
        cwd=str(Path(__file__).resolve().parents[2]),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=(os.name == 'posix'))
    async def heartbeat():
        while True:
            activity.heartbeat({'pid': proc.pid})
            await asyncio.sleep(2)
    pulse = asyncio.create_task(heartbeat())
    try:
        output, _ = await proc.communicate(json.dumps(call).encode())
        if proc.returncode:
            raise ApplicationError('Tool subprocess failed; inspect external state before retry',
                                   type=TOOL_UNCERTAIN, non_retryable=True)
        raw_result = json.loads(output)['result']
        if isinstance(raw_result, str) and len(raw_result) > MAX_ACTIVITY_TOOL_OUTPUT_CHARS:
            omitted = len(raw_result) - MAX_ACTIVITY_TOOL_OUTPUT_CHARS
            return (raw_result[:MAX_ACTIVITY_TOOL_OUTPUT_CHARS]
                    + f'\n...[截断：原始结果 {len(raw_result)} 字符，已省略 {omitted} 字符]')
        return raw_result
    finally:
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        if proc.returncode is None:
            if os.name == 'posix':
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            await proc.wait()


@activity.defn(name='lamix_notify')
async def notify(data: dict) -> None:
    from src.platforms.manager import PlatformManager
    mgr = PlatformManager.instance()
    task = data['task']
    adapter = mgr._adapters.get(task['platform'])
    if adapter is None:
        raise RuntimeError('Delivery adapter unavailable; result remains in workflow history')
    await adapter.send(task['chat_id'], data['result'], thread_id=task.get('thread_id'))
