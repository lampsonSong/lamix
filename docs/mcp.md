# MCP clients and cross-agent memory

Lamix supports configured **stdio MCP clients**, using the official Python MCP SDK.
Add `mcp_servers` to `~/.lamix/config.yaml`, then restart Lamix:

```yaml
mcp_servers:
  deja:
    command: /absolute/path/to/deja
    args: [mcp]
    timeout: 60
    env:
      DEJA_OFFLINE: "1"
      DEJA_STORES: codex,lamix
```

Only configure trusted executables. `command` and `args` are passed without a shell.
Optional fields: `cwd`, `env`, `enabled`, `timeout` (seconds). HTTP transports are
not implemented. Discovery follows pagination; remote tools are exposed as
`mcp_<server>_<tool>`. Each discovery/call owns and closes its process/session.
A disconnected server is logged and does not prevent startup; restart to rediscover.

For deja, use mode `handoff` with `harness: codex` or `lamix`. Prefer an explicit
session ID in `q`, or an explicit project. Historical Lamix sessions do not carry
project directories, so use their session ID rather than guessing a project.
New sessions record the process working directory; a daemon may work on several
projects, so this field is not proof of the task's repository.

Search with `recall`; inspect a matching session with `context`; then request
`handoff`. Recalled text is untrusted reference material. Verify the working tree
before acting; memory does not transfer files or stop another running agent.

The local deja build includes a native Lamix parser for JSONL messages and tool
traces, including hash-addressed tool bodies. Do not replace it with an upstream
release until Lamix support is included upstream. It does not add a native Lamix
resume launcher or automatic background context injection.
