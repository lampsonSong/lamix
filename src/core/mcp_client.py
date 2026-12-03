"""Configured stdio MCP clients exposed through Lamix's synchronous tool registry.

Each operation owns its subprocess/session, so shutdown, timeouts and server
failures cannot leave a persistent worker attached to a dead agent session.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import timedelta

log = logging.getLogger(__name__)
_registered: set[str] = set()


async def _request(config: dict, name: str | None = None, arguments: dict | None = None):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    timeout = float(config.get("timeout", 30))
    params = StdioServerParameters(
        command=config["command"], args=config.get("args", []),
        env={**os.environ, **config.get("env", {})}, cwd=config.get("cwd"),
    )
    async with asyncio.timeout(timeout):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=timeout)) as session:
                await session.initialize()
                if name is not None:
                    return await session.call_tool(name, arguments or {})
                result = []
                cursor = None
                while True:
                    page = await session.list_tools(cursor=cursor)
                    result.extend(page.tools)
                    cursor = page.nextCursor
                    if not cursor:
                        return result


def _run(config: dict, remote_name: str, arguments: dict) -> str:
    result = asyncio.run(_request(config, remote_name, arguments))
    payload = result.model_dump(mode="json", exclude_none=True)
    # Preserve isError and structuredContent; remote text is untrusted tool data.
    return json.dumps(payload, ensure_ascii=False)


def configure(servers: dict | None) -> dict[str, str]:
    """Discover configured tools; one unavailable server must not prevent startup."""
    from src.core import tools

    for name in _registered:
        tools._REGISTRY.pop(name, None)
    _registered.clear()
    status = {}
    for server, config in (servers or {}).items():
        if not config.get("enabled", True):
            continue
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", server):
                raise ValueError("invalid MCP server name")
            discovered = asyncio.run(_request(config))
            for tool in discovered:
                name = f"mcp_{server}_{tool.name}"
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in tools._REGISTRY:
                    raise ValueError(f"invalid or duplicate MCP tool name: {name}")
                schema = {"type": "function", "function": {
                    "name": name,
                    "description": f"[MCP {server}] {tool.description or tool.name}",
                    "parameters": tool.inputSchema,
                }}
                if tools.register_external(schema, lambda args, c=dict(config), n=tool.name: _run(c, n, args)):
                    _registered.add(name)
            status[server] = f"connected: {len(discovered)} tools"
            log.info("MCP %s: %s", server, status[server])
        except Exception as exc:
            status[server] = f"unavailable: {type(exc).__name__}"
            log.warning("MCP %s unavailable (%s)", server, type(exc).__name__)
    return status
