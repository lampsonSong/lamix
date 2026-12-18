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

Existing background commands route through Temporal when enabled. The assistant can
also submit a task itself with the `background_submit` tool; it goes through the same
`Session.submit_background` path as `/background` and is refused inside durable tasks
(no live session there). Each task has
separate model-decision, tool, and notification Activities. Restarting the workflow
worker replays recorded decisions and completed activities rather than rerunning
the entire agent. Task list/cancel use Temporal instead of the in-memory dictionary.
The worker runs inside PlatformManager; ordinary chats and APScheduler are unchanged.

## Recovery contract

- Model decisions heartbeat (5s pulse, 30s timeout) and allow up to three Activity
  attempts, in addition to existing model fallback retries. A worker killed
  mid-decision is retried on the next worker; an unrecorded response may incur
  another model call.
- Tools: a retry happens only when the previous attempt never started a
  subprocess. The tool pid travels in heartbeat details, so an attempt that already
  started one kills that leftover process and fails as `ToolSideEffectUncertain`
  instead of rerunning. This is not exactly-once execution of external systems;
  inspect real-world state before creating a replacement task.
- Tool subprocesses heartbeat and kill their own process group when their parent
  disappears, so a SIGKILLed worker leaves no orphan. Cancellation also kills the
  local process group on POSIX. Neither can undo remote operations already submitted.
- Notification: one attempt for the answer, to avoid duplicate messages. A failed
  workflow additionally sends a best-effort failure notice (three attempts) with
  the deepest cause; `status.notice_delivered` records whether it went out, and the
  failure stays in workflow history even when it does not.
- Model requests already in flight may finish after cancellation; no subsequent tool
  step is scheduled by the cancelled workflow.
- Step budget: 200 decision steps per task by default (`task['max_steps']` overrides).
  Six steps before the limit the agent is told to stop starting long work and report.
  At the limit one tool-less decision writes a progress report, which is delivered
  as the only notice; the workflow then still ends as Failed. A report that cannot
  be written falls back to the ordinary failure notice. A task that polls a long job
  for hours should not rely on this budget alone: history grows with every tool
  result, so automatic compaction, Continue-As-New, human approval signals, automatic
  multi-agent delegation, and durable recurring schedules remain out of scope.

Tools execute in isolated subprocesses. Tools depending on a live in-process session,
scheduler, or activated tool-group state are not supported by this execution mode.
Use ordinary chat for these controls. Large contexts may hit Temporal payload/history
limits; do not use this version for unbounded conversations or full-file archives.

## Verification

`pytest tests/test_temporal_workflow.py` starts an ephemeral real Temporal service
(no model or message sends). It checks workflow-worker replacement without repeating
a recorded decision, cancellation reaching a running Activity, decide retry with
heartbeat timeout, a blocking sync activity keeping its heartbeat alive, failure
notification to the owner, and the tool rerun guard.

Out-of-band check against a real server, with a real `kill -9` of the worker process:
a task killed during a model decision is retried on the next worker and completes
with its answer delivered; a task killed during a tool leaves no orphan process, fails
with `ToolSideEffectUncertain`, and the failure notice still reaches the owner.
