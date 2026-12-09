"""Specialist Agents framework (Rev 2.0 Capability 8, T12).

Two tables: ``agent_definitions`` — specialist profiles as data
(name, slug, prompt scope, a validated tool subset of the existing
registry as JSON, optional model preference); and
``agent_assignments`` — a delegation of one definition to one task
with a user scope note and lifecycle status. The assignment's
``plan_id`` is a value reference (the audit_events rule): the plan
produced under the assignment is the attribution anchor and its
persisted specialist metadata is what the executor enforces.

Frozen static DDL in the style of 0002/0005/0006/0010/0011.
Downgrade reverses exactly this addition. Production runs
PERSISTENCE_DDL_MODE=ensure, where these tables are created by the
shared-metadata ``create_all`` path (registered on persistence's
metadata in ``apps/api/core/task_store.py``); this migration serves
the migration regime. Built-in definitions are seeded at runtime by
``TaskStore.ensure_specialist_definitions`` (data, not schema), so
no seed rows live here.

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    "CREATE TABLE agent_definitions (\n\tid VARCHAR(36) NOT NULL, \n\tname VARCHAR(80) NOT NULL, \n\tslug VARCHAR(48) NOT NULL, \n\tdescription TEXT NOT NULL, \n\tsystem_prompt_scope TEXT NOT NULL, \n\tallowed_tools_json TEXT NOT NULL, \n\tmodel_preference VARCHAR(120), \n\tenabled INTEGER NOT NULL, \n\tis_builtin INTEGER NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (slug)\n)",
    "CREATE TABLE agent_assignments (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tdefinition_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tscope_note TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tplan_id VARCHAR(36), \n\tcreated_by VARCHAR(36) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(definition_id) REFERENCES agent_definitions (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)",
    "CREATE INDEX ix_agent_assignments_task_id ON agent_assignments (task_id)",
    "CREATE INDEX ix_agent_assignments_definition_id ON agent_assignments (definition_id)",
]

_DOWN = [
    "DROP TABLE agent_assignments",
    "DROP TABLE agent_definitions",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
