"""Isolated tool process so cancellation can stop local execution."""
import json
import sys
from src.core.config import load_config
from src.core.mcp_client import configure
from src.core.tools import dispatch


def main():
    call = json.load(sys.stdin)
    if call['name'] in {'session', 'activate_tool_group', 'task_schedule', 'task_list', 'task_cancel'}:
        raise ValueError('Tool requires a live Lamix session and is unavailable in durable tasks')
    import contextlib
    # Tool diagnostics must not corrupt the structured stdout response.
    with contextlib.redirect_stdout(sys.stderr):
        configure(load_config().get('mcp_servers'))
        result = dispatch(call['name'], call['raw_arguments'])
    sys.stdout.write(json.dumps({'result': result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
