"""Phase 2 schema: managed task workspaces + engineering checkpoints,
the tasks.kind discriminator (feature | debug) and file_changes'
applied_diff (the real diff measured after an approved apply).

Frozen static DDL in the style of 0002. Downgrade reverses exactly
these additions.

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE task_workspaces (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tpath TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)',
    'CREATE UNIQUE INDEX ix_task_workspaces_task_id ON task_workspaces (task_id)',
    'CREATE INDEX ix_task_workspaces_project_id ON task_workspaces (project_id)',
    'CREATE TABLE checkpoints (\n\tid VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36) NOT NULL, \n\tplan_id VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tworkspace_id VARCHAR(36), \n\tstorage_path TEXT NOT NULL, \n\tmanifest_json TEXT NOT NULL, \n\tmanifest_hash VARCHAR(64) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\trestored_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE, \n\tFOREIGN KEY(plan_id) REFERENCES plans (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id), \n\tFOREIGN KEY(workspace_id) REFERENCES task_workspaces (id)\n)',
    'CREATE INDEX ix_checkpoints_task_id ON checkpoints (task_id)',
    'CREATE INDEX ix_checkpoints_project_id ON checkpoints (project_id)',
    "ALTER TABLE tasks ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT 'feature'",
    'ALTER TABLE file_changes ADD COLUMN applied_diff TEXT',
]

_DOWN = [
    'ALTER TABLE file_changes DROP COLUMN applied_diff',
    'ALTER TABLE tasks DROP COLUMN kind',
    'DROP TABLE checkpoints',
    'DROP TABLE task_workspaces',
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
