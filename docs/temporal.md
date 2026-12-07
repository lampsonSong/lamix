# Durable background tasks (opt-in)

Install `uv sync --extra temporal` (plus `--extra all` for existing integrations).
Run a local Temporal server with a persistent database:

```sh
mkdir -p "$HOME/.lamix/temporal"
temporal server start-dev --ip 127.0.0.1 --db-filename "$HOME/.lamix/temporal/server.db"
```

Add to `~/.lamix/config.yaml`, then restart Lamix:

```yaml
temporal:
  enabled: true
  address: localhost:7233
  namespace: default
  task_queue: lamix-background
```

The server must be running before Lamix starts. The development server is for
local use; production deployments need a managed or production Temporal service.
No credentials are placed in Workflow input: activities load local model settings.
Conversation context and tool results *are* stored in Temporal history, so use a
trusted local server. This version does not configure cloud credentials or payload
encryption.

Existing background commands route through Temporal when enabled. Each task has
separate model-decision, tool, and notification Activities. Restarting the workflow
worker replays recorded decisions and completed activities rather than rerunning
the entire agent. Task list/cancel use Temporal instead of the in-memory dictionary.
The worker runs inside PlatformManager; ordinary chats and APScheduler are unchanged.

## Recovery contract

- Model decisions: at most three Activity attempts, in addition to existing model
  fallback retries. An unrecorded response may incur another model call.
- Tools: one attempt. Unknown side effects are not assumed idempotent. A crash or
  timeout during a tool fails the workflow; inspect real-world state before creating
  a replacement task. This is not exactly-once execution of external systems.
- Tool subprocesses heartbeat; cancellation kills the local process group on POSIX.
  This cannot undo remote operations already submitted or detached remote jobs.
- Notification: one attempt to avoid duplicate messages. Delivery failure leaves a
  failed workflow with the answer in its history; it is not silently discarded.
- Model requests already in flight may finish after cancellation; no subsequent tool
  step is scheduled by the cancelled workflow.
- Fifty decision steps per task, then an explicit failure. Automatic compaction,
  Continue-As-New, human approval signals, automatic multi-agent delegation, and
  durable recurring schedules are not part of this first integration.

Tools execute in isolated subprocesses. Tools depending on a live in-process session,
scheduler, or activated tool-group state are not supported by this execution mode.
Use ordinary chat for these controls. Large contexts may hit Temporal payload/history
limits; do not use this version for unbounded conversations or full-file archives.

## Verification

`pytest tests/test_temporal_workflow.py` starts an ephemeral real Temporal service
(no model or message sends). It checks workflow-worker replacement without repeating
a recorded decision, and cancellation reaching a running Activity. Initial execution
may download the official local test server. These tests do not simulate an OS kill
in the middle of a non-idempotent external operation.
