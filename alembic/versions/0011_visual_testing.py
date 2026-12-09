"""Visual Testing Intelligence runs (Rev 2.0 Capability 6, T11).

One table: ``visual_test_runs`` — a screenshot capture of a target URL
for a project, with its baseline flag and pixel-diff metrics.
``project_id`` is a real foreign key; ``task_id`` / ``test_run_id`` /
``baseline_run_id`` are indexed value references (the audit_events
rule): a visual run is verification evidence and must survive
deletion of the task it was attached to. PNG artifacts live on disk
under the customer workspace root; only their relative refs and the
diff metrics are stored here.

Frozen static DDL in the style of 0002/0005/0006/0010. Downgrade
reverses exactly this addition. Production runs
PERSISTENCE_DDL_MODE=ensure, where this table is created by the
shared-metadata ``create_all`` path (the table is registered on
persistence's metadata in ``apps/api/core/task_store.py``); this
migration serves the migration regime.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    "CREATE TABLE visual_test_runs (\n\tid VARCHAR(36) NOT NULL, \n\tproject_id VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\ttask_id VARCHAR(36), \n\ttest_run_id VARCHAR(36), \n\ttarget_url TEXT NOT NULL, \n\tviewport VARCHAR(16) NOT NULL, \n\tviewport_width INTEGER NOT NULL, \n\tviewport_height INTEGER NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tis_baseline INTEGER NOT NULL, \n\tbaseline_run_id VARCHAR(36), \n\tdiff_ratio FLOAT, \n\tthreshold FLOAT NOT NULL, \n\tcapture_path TEXT, \n\tdiff_path TEXT, \n\terror TEXT, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tfinished_at VARCHAR(40), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)",
    "CREATE INDEX ix_visual_test_runs_project_id ON visual_test_runs (project_id)",
    "CREATE INDEX ix_visual_test_runs_task_id ON visual_test_runs (task_id)",
]

_DOWN = [
    "DROP TABLE visual_test_runs",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)
