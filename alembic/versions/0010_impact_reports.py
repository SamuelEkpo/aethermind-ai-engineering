"""Change Impact Analysis reports (Rev 2.0 Capability 5, T10).

One table: ``impact_reports`` — a persisted impact analysis over a
project's latest architecture snapshot. ``project_id`` is a real
foreign key; ``task_id`` / ``plan_id`` / ``snapshot_id`` are indexed
value references (the audit_events rule): a report is evidence about
a plan and must survive deletion of the task or plan it describes.
The analysis input ({files, symbols}) and the full report (with its
per-item evidence) are stored as canonical JSON, so the row is
self-contained.

Frozen static DDL in the style of 0002/0005/0006. Downgrade reverses
exactly this addition. Production runs PERSISTENCE_DDL_MODE=ensure,
where this table is created by the shared-metadata ``create_all``
path (the table is registered on persistence's metadata in
``apps/api/core/task_store.py``); this migration serves the
migration regime.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE impact_reports (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36), \n\tplan_id VARCHAR(36), \n\tsnapshot_id VARCHAR(36), \n\tinput_json TEXT NOT NULL, \n\treport_json TEXT NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE INDEX ix_impact_reports_project_id ON impact_reports (project_id)',
    'CREATE INDEX ix_impact_reports_task_id ON impact_reports (task_id)',
]

_DOWN = [
    'DROP TABLE impact_reports',
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
