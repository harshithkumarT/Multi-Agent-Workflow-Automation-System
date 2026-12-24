"""Postgres advisory lock namespaces.

Every advisory lock uses the two-key form `pg_advisory_*lock(namespace, key)`, with
`key = hashtext(...)` and one namespace per purpose, so keys from different features
can never collide. Define new namespaces here only.
"""

# Held for a whole workflow segment, so two jobs never run one task's graph at once
# (app.workflow.runner.task_lock). Session level.
TASK_SEGMENT = 1
# Serialises one task's event inserts until commit, so event ids become visible in
# order (app.events). Transaction level.
TASK_EVENTS = 2
# Lets many workers start at once while one creates LangGraph's checkpoint tables
# (app.workflow.runner.setup_checkpointer). Session level.
CHECKPOINTER_SETUP = 3
