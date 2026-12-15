"""Opt-in Temporal execution for background tasks."""

# Tools that need the live in-process session (or the APScheduler handle) and therefore
# cannot run inside a durable task: the decide activity hides them from the model and the
# tool subprocess refuses to run them. Both checks read this one list.
SESSION_ONLY_TOOLS = frozenset({
    'session', 'activate_tool_group', 'task_schedule', 'task_list', 'task_cancel',
    'background_submit',
})
