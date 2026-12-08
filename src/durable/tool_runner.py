"""Isolated tool process so cancellation can stop local execution."""
import json
import os
import signal
import sys
import threading
import time


def _exit_when_worker_dies(interval: float = 2.0) -> None:
    """A killed worker must not leave this process and its children running.

    The activity heartbeats from the worker, so a SIGKILLed worker cannot clean up.
    Reparenting is the signal that the owner is gone.
    """
    parent = os.getppid()
    while True:
        time.sleep(interval)
        if os.getppid() != parent:
            try:
                os.killpg(os.getpgrp(), signal.SIGKILL)
            except OSError:
                pass
            os._exit(1)


def main():
    call = json.load(sys.stdin)
    if call['name'] in {'session', 'activate_tool_group', 'task_schedule', 'task_list', 'task_cancel'}:
        raise ValueError('Tool requires a live Lamix session and is unavailable in durable tasks')
    if os.name == 'posix' and os.getpgrp() == os.getpid():
        # Only lead our own group (start_new_session), so killing it cannot hit the worker.
        threading.Thread(target=_exit_when_worker_dies, daemon=True).start()
    import contextlib
    # Tool diagnostics must not corrupt the structured stdout response.
    with contextlib.redirect_stdout(sys.stderr):
        from src.core.config import load_config
        from src.core.mcp_client import configure
        from src.core.tools import dispatch
        configure(load_config().get('mcp_servers'))
        result = dispatch(call['name'], call['raw_arguments'])
    sys.stdout.write(json.dumps({'result': result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
