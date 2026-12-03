import asyncio
import sys
import pytest
from src.core.mcp_client import _request, _run, configure

@pytest.fixture
def server(tmp_path):
    script = tmp_path / 'server.py'
    script.write_text('''from mcp.server.fastmcp import FastMCP
m = FastMCP("test")
@m.tool()
def echo(text: str) -> str:
    return "echo:" + text
m.run(transport="stdio")
''')
    return {'command': sys.executable, 'args': [str(script)], 'timeout': 10}

def test_discovery_call_and_registration(server):
    from src.core import tools
    discovered = asyncio.run(_request(server))
    assert [t.name for t in discovered] == ['echo']
    assert 'echo:hello' in _run(server, 'echo', {'text': 'hello'})
    assert configure({'test': server})['test'].startswith('connected')
    assert 'echo:world' in tools.dispatch('mcp_test_echo', {'text':'world'})
    configure({})
    assert 'mcp_test_echo' not in tools._REGISTRY

def test_unavailable_does_not_break_startup():
    assert configure({'missing': {'command':'/nonexistent/lamix-test'}})['missing'].startswith('unavailable')

def test_timeout():
    cfg={'command':sys.executable,'args':['-c','import time; time.sleep(20)'],'timeout':0.2}
    with pytest.raises((TimeoutError, BaseExceptionGroup)):
        asyncio.run(_request(cfg))
