"""Non-deterministic work stays outside workflow replay."""
from temporalio import activity


@activity.defn(name='lamix_decide')
def decide(data: dict) -> dict:
    from src.core.config import load_config
    from src.core.session import _create_llm
    from src.core.agent import Agent
    from src.core import tools
    from dataclasses import asdict
    llm, adapter = _create_llm(load_config(), channel=data['channel'])
    llm.messages = data['messages']
    agent = Agent(llm, adapter)
    unsupported = {'session', 'activate_tool_group', 'task_schedule', 'task_list', 'task_cancel'}
    schemas = [s for s in tools.get_all_schemas() if s['function']['name'] not in unsupported]
    response = agent._chat_with_fallback(tools=schemas)
    parsed = agent.adapter.parse_response(response)
    return {'messages': agent.llm.messages + [response.choices[0].message.model_dump(exclude_none=True)],
            'calls': [asdict(c) for c in parsed.tool_calls], 'content': parsed.content or ''}


@activity.defn(name='lamix_tool')
async def execute_tool(call: dict) -> str:
    import asyncio
    import json
    import os
    import signal
    import sys
    from pathlib import Path
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'src.durable.tool_runner',
        cwd=str(Path(__file__).resolve().parents[2]),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=(os.name == 'posix'))
    async def heartbeat():
        while True:
            activity.heartbeat()
            await asyncio.sleep(2)
    pulse = asyncio.create_task(heartbeat())
    try:
        output, _ = await proc.communicate(json.dumps(call).encode())
        if proc.returncode:
            raise RuntimeError('Tool subprocess failed; inspect external state before retry')
        return json.loads(output)['result']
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
